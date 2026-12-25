"""聚合网关（8080 端口）核心引擎 —— 纯逻辑，无网络 I/O。

设计决策（务必先读）：
1. 会话粘性 key = (virtual_model_id, session_id)。同一 session_id 在不同虚拟模型下
   拥有独立的粘性条目，互不影响（同一物理端口可被多个虚拟模型复用）。
2. 熔断粒度 = 端口（port）。trip(port) 会摘除该端口下*所有*虚拟模型池中的*所有*成员——
   一个端口可能同时服务 agg:sonnet 和 agg:opus，两者都会失去该端口。
3. 429 / 限流 ≠ 配额耗尽。quotaErrorPatterns 是独立配置，与 server.py 里翻译 429 用的
   _VENDOR_ERROR_PATTERNS 完全分离。429 类文本（rate_limit_exceeded / too_many_requests /
   ResourceExhausted / rate_limit_error）绝不触发熔断；只有 "insufficient credit" /
   "quota exceeded" / "余额不足" 这类配额耗尽文本才触发熔断。
4. **熔断只认欠费**（2026-09-28 收窄）：仅 402 与配额文本命中才 trip 端口。
   400/401/403（客户端体、凭据失效、WAF 拦截）与 429/5xx/408 一样属瞬时故障，
   只换端点重试、不摘端口——瞬时故障熔断会连带摘掉该端口服务的所有虚拟模型。
   依据：8093(opencode-zen) 一次 16.8s 慢响应后的 403 让整个端口被摘 300s。
5. 降级池（fallbackPool）成功后不更新会话粘性——降级是临时逃生舱，会话仍应偏好默认池，
   下次请求继续走默认池 + 粘性优先，除非粘性成员被熔断。
6. 重试语义：defaultRetries 是默认池最多尝试次数（含首次），每次尝试挑选不同成员
   （避免反复打同一个失败成员）。粘性成员失败但未被熔断 → 不更新粘性；
   粘性成员被熔断 → 后续请求会重新粘到新的成功成员。
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import random
import re
import time
from dataclasses import dataclass, field

from gateways.errors import ErrorDecision, classify_error


class AllPoolsExhausted(Exception):
    """默认池与降级池均尝试失败。"""

    def __init__(
        self,
        message: str,
        last_error: Exception | None = None,
        *,
        last_decision: ErrorDecision | None = None,
        retry_after: int | None = None,
        uniform_status: bool = True,
    ) -> None:
        super().__init__(message)
        self.last_error = last_error
        self.last_decision = last_decision
        self.retry_after = retry_after
        self.uniform_status = uniform_status


async def _discard_response(result) -> None:
    """关闭并丢弃被聚合引擎放弃的响应，释放连接池槽位。

    send_fn 以 stream=True 发送请求，返回的 httpx 响应若既不读也不关，
    底层连接永远无法归还池：对端（本地成员端口）关闭后 socket 变
    CLOSE-WAIT，累积占满 max_connections 后所有新请求 PoolTimeout
    → 全池瘫痪（2026-09-07 claude-sonnet-5:agg 全天 503 事故根因）。
    仅对真正的 httpx 响应调用 aclose；测试注入的 str/fake 静默跳过。
    异常吞掉（旁路清理，绝不影响重试主链路）。
    """
    aclose = getattr(result, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except Exception:  # noqa: BLE001 - 旁路清理，绝不影响主链路
        pass


@dataclass(frozen=True)
class PoolMember:
    port: int
    model: str
    weight: float
    # 可选思考等级（对齐 opencode --variant / OpenAI reasoning_effort）：
    # None = default，聚合层不干预客户端自带的思考等级；非空则转发时强制覆盖。
    variant: str | None = None
    raw: dict = field(default_factory=dict, compare=False, repr=False)

    @property
    def key(self) -> tuple[int, str]:
        return (self.port, self.model)


@dataclass
class BreakerState:
    state: str  # "normal" | "tripped" | "probing"
    reason: str = ""
    tripped_at: float = 0.0
    probes: int = 0


@dataclass
class MemberStats:
    requests: int = 0
    ok: int = 0
    err: int = 0
    degraded: int = 0
    latency_sum_ms: float = 0.0
    latency_count: int = 0
    error_types: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        avg = self.latency_sum_ms / self.latency_count if self.latency_count else 0.0
        return {
            "requests": self.requests,
            "ok": self.ok,
            "err": self.err,
            "degraded": self.degraded,
            "avg_latency_ms": avg,
            "error_types": dict(self.error_types),
        }


@dataclass
class _VirtualModelConfig:
    default_pool: list[PoolMember]
    fallback_pool: list[PoolMember]
    default_retries: int
    fallback_retries: int


@dataclass
class _SessionEntry:
    member: PoolMember
    expires_at: float


class AggregatorEngine:
    def __init__(
        self,
        target: dict,
        *,
        clock=None,
        rng: random.Random | None = None,
        sleep_fn=None,
    ) -> None:
        self._clock = clock or time.time
        self._rng = rng or random.Random()
        self._sleep_fn = sleep_fn or asyncio.sleep
        self._breakers: dict[int, BreakerState] = {}
        self._sessions: OrderedDict[tuple[str, str], _SessionEntry] = OrderedDict()
        self._stats: dict[tuple[str, int, str], MemberStats] = {}
        self._session_hits = 0
        self._session_lookups = 0
        self._models: dict[str, _VirtualModelConfig] = {}
        self._quota_patterns: list[re.Pattern] = []
        self._session_ttl: float = 3600.0
        self._probe_interval: float = 300.0
        self._retry_backoff_s: float = 0.05
        self._max_sessions: int = 10000
        self._started_at: float = self._clock()
        self.reload(target)

    @classmethod
    def from_target(cls, target: dict, **kw) -> "AggregatorEngine":
        return cls(target, **kw)

    # ─── 配置装载 ───

    def reload(self, target: dict) -> None:
        """热重载：重算池成员/配置。会话缓存与熔断状态对仍存在的端口保留；
        被移除端口的熔断状态清除（该端口不再属于任何虚拟模型池）。"""
        defaults = target.get("poolDefaults", {}) or {}
        default_weight = defaults.get("weight", 1)
        default_retries_g = defaults.get("defaultRetries", 2)
        fallback_retries_g = defaults.get("fallbackRetries", 1)
        self._session_ttl = float(defaults.get("sessionAffinityTtlSeconds", 3600))
        self._probe_interval = float(defaults.get("probeIntervalSeconds", 300))

        try:
            backoff_ms = float(defaults.get("retryBackoffMs", 50))
        except (TypeError, ValueError):
            backoff_ms = 50.0
        self._retry_backoff_s = min(max(backoff_ms, 0.0), 5000.0) / 1000.0

        try:
            max_sessions = int(defaults.get("maxSessions", 10000))
        except (TypeError, ValueError):
            max_sessions = 10000
        self._max_sessions = max(max_sessions, 1)

        patterns = target.get("quotaErrorPatterns", []) or []
        self._quota_patterns = [re.compile(p, re.IGNORECASE) for p in patterns]

        virtual_models = target.get("virtualModels", {}) or {}
        new_models: dict[str, _VirtualModelConfig] = {}
        known_ports: set[int] = set()

        for vm_id, vm_cfg in virtual_models.items():
            default_pool_raw = vm_cfg.get("defaultPool") or []
            if not default_pool_raw:
                raise ValueError(f"virtual model {vm_id!r} 的 defaultPool 不能为空")
            default_pool = [self._build_member(m, default_weight) for m in default_pool_raw]
            fallback_pool_raw = vm_cfg.get("fallbackPool") or []
            fallback_pool = [self._build_member(m, default_weight) for m in fallback_pool_raw]

            for m in default_pool + fallback_pool:
                known_ports.add(m.port)

            new_models[vm_id] = _VirtualModelConfig(
                default_pool=default_pool,
                fallback_pool=fallback_pool,
                default_retries=vm_cfg.get("defaultRetries", default_retries_g),
                fallback_retries=vm_cfg.get("fallbackRetries", fallback_retries_g),
            )

        self._models = new_models

        # 清除不再被任何虚拟模型引用的端口的熔断状态
        for port in list(self._breakers.keys()):
            if port not in known_ports:
                del self._breakers[port]

        # 清理/刷新会话缓存：已删除 VM 或已从 defaultPool 移除的成员删除，仍在的刷新成员定义
        for key in list(self._sessions.keys()):
            vm_id, _ = key
            vm = self._models.get(vm_id)
            if vm is None:
                del self._sessions[key]
                continue
            entry = self._sessions[key]
            new_member = next((m for m in vm.default_pool if m.key == entry.member.key), None)
            if new_member is None:
                del self._sessions[key]
            else:
                entry.member = new_member
        self._evict_sessions_if_needed(self._clock())

        # 裁剪不再属于任何虚拟模型（defaultPool 或 fallbackPool）的统计条目
        valid_stat_keys: set[tuple[str, int, str]] = set()
        for vm_id, vm in self._models.items():
            for m in vm.default_pool + vm.fallback_pool:
                valid_stat_keys.add((vm_id, m.port, m.model))
                valid_stat_keys.add(("", m.port, m.model))
        for skey in list(self._stats.keys()):
            if skey not in valid_stat_keys:
                del self._stats[skey]

    @staticmethod
    def _build_member(m: dict, default_weight: float) -> PoolMember:
        # variant 归一化：缺失 / 非字符串 / 空串 / 纯空白 → None（default 不干预）；
        # 其余 strip 后作为思考等级下发给下游。
        raw_variant = m.get("variant")
        variant = raw_variant.strip() if isinstance(raw_variant, str) and raw_variant.strip() else None
        return PoolMember(
            port=m["port"],
            model=m["model"],
            weight=m.get("weight", default_weight),
            variant=variant,
            raw=m,
        )

    # ─── 查询 ───

    def list_virtual_models(self) -> list[str]:
        return list(self._models.keys())

    def has_virtual_model(self, model_id: str) -> bool:
        return model_id in self._models

    def _require_vm(self, virtual_model_id: str) -> _VirtualModelConfig:
        vm = self._models.get(virtual_model_id)
        if vm is None:
            raise ValueError(f"未知虚拟模型: {virtual_model_id!r}")
        return vm

    # ─── 熔断 ───

    def _is_tripped(self, port: int) -> bool:
        b = self._breakers.get(port)
        return b is not None and b.state in ("tripped", "probing")

    def trip(self, port: int, reason: str) -> None:
        self._breakers[port] = BreakerState(state="tripped", reason=reason, tripped_at=self._clock(), probes=0)

    def record_probe_result(self, port: int, ok: bool) -> None:
        b = self._breakers.get(port)
        if b is None:
            return
        if ok:
            del self._breakers[port]
        else:
            b.state = "tripped"
            b.tripped_at = self._clock()

    def probe_due_ports(self) -> list[int]:
        now = self._clock()
        due = []
        for port, b in self._breakers.items():
            if b.state == "tripped" and (now - b.tripped_at) >= self._probe_interval:
                b.state = "probing"
                b.probes += 1
                due.append(port)
        return due

    def tripped_ports(self) -> dict[int, BreakerState]:
        return dict(self._breakers)

    def get_probe_info(self, port: int) -> tuple[str | None, str]:
        """返回端口探测所需的 (首个配置模型, 熔断原因)。defaultPool 优先于 fallbackPool。"""
        breaker = self._breakers.get(port)
        reason = breaker.reason if breaker is not None else ""
        for vm in self._models.values():
            for m in vm.default_pool:
                if m.port == port:
                    return m.model, reason
        for vm in self._models.values():
            for m in vm.fallback_pool:
                if m.port == port:
                    return m.model, reason
        return None, reason

    # ─── 选择逻辑 ───

    def _available(self, pool: list[PoolMember]) -> list[PoolMember]:
        return [m for m in pool if not self._is_tripped(m.port)]

    def _weighted_choice(self, members: list[PoolMember]) -> PoolMember:
        if not members:
            raise ValueError("候选成员池为空")
        total = sum(m.weight for m in members)
        if total <= 0:
            return self._rng.choice(members)
        r = self._rng.uniform(0, total)
        upto = 0.0
        for m in members:
            upto += m.weight
            if r <= upto:
                return m
        return members[-1]

    def _session_key(self, virtual_model_id: str, session_id: str) -> tuple[str, str]:
        return (virtual_model_id, session_id)

    def _get_sticky(self, virtual_model_id: str, session_id: str | None) -> PoolMember | None:
        if session_id is None:
            return None
        self._session_lookups += 1
        key = self._session_key(virtual_model_id, session_id)
        entry = self._sessions.get(key)
        if entry is None:
            return None
        if self._clock() >= entry.expires_at:
            del self._sessions[key]
            return None
        if self._is_tripped(entry.member.port):
            return None
        self._sessions.move_to_end(key)
        self._session_hits += 1
        return entry.member

    def _evict_sessions_if_needed(self, now: float) -> None:
        if len(self._sessions) <= self._max_sessions:
            return
        expired_keys = [k for k, v in self._sessions.items() if now >= v.expires_at]
        for k in expired_keys:
            del self._sessions[k]
        while len(self._sessions) > self._max_sessions:
            self._sessions.popitem(last=False)

    def _set_sticky(self, virtual_model_id: str, session_id: str | None, member: PoolMember) -> None:
        if session_id is None:
            return
        now = self._clock()
        key = self._session_key(virtual_model_id, session_id)
        self._sessions[key] = _SessionEntry(member=member, expires_at=now + self._session_ttl)
        self._sessions.move_to_end(key)
        self._evict_sessions_if_needed(now)

    def pick_member(self, virtual_model_id: str, session_id: str | None) -> PoolMember:
        vm = self._require_vm(virtual_model_id)
        sticky = self._get_sticky(virtual_model_id, session_id)
        if sticky is not None:
            return sticky
        available = self._available(vm.default_pool)
        if not available:
            raise ValueError(f"虚拟模型 {virtual_model_id!r} 无可用默认池成员（全部熔断）")
        member = self._weighted_choice(available)
        self._set_sticky(virtual_model_id, session_id, member)
        return member

    # ─── 编排 ───

    def quota_error(self, body_text: str) -> bool:
        return any(p.search(body_text) for p in self._quota_patterns)

    def classify_failure(
        self,
        status_code: int | None,
        body_text: str,
        quota_error_fn=None,
    ) -> str:
        """委托统一契约 classify_error() 并映射为历史五分类字符串。"""
        if status_code is not None and 200 <= status_code < 300:
            return "success"
        if status_code is None:
            fn = quota_error_fn if quota_error_fn is not None else self.quota_error
            return "retry_other_or_fallback" if fn(body_text) else "success"

        if quota_error_fn is not None:
            if quota_error_fn(body_text):
                if not body_text and status_code not in (404, 408, 413, 422, 504, 524, 529):
                    return "retry_other_or_fallback"
                patterns: list[re.Pattern] = [re.compile(r"(?s).*")]
            else:
                patterns = []
        else:
            patterns = self._quota_patterns

        decision = classify_error(status_code, body_text, quota_patterns=patterns)
        if decision.pool_action == "trip_port_and_failover":
            return "retry_other_or_fallback"
        if decision.pool_action == "retry_same_then_failover":
            return "retry_same"
        if decision.pool_action == "failover_immediately":
            return "retry_other"
        if decision.error_code == "unclassified":
            return "unclassified"
        return "pass_through_to_client"

    @staticmethod
    def _record_decision(failure_state: dict | None, decision: ErrorDecision) -> None:
        if failure_state is None:
            return
        failure_state["last_decision"] = decision
        failure_state["seen_statuses"].add(decision.http_status)
        if decision.http_status in (429, 503, 529) and decision.retry_after is not None:
            cur = failure_state["min_retry_after"]
            failure_state["min_retry_after"] = (
                decision.retry_after if cur is None else min(cur, decision.retry_after)
            )

    @staticmethod
    def _log_warning(msg: str) -> None:
        try:
            import server as _srv
            _srv.logger.warning(msg)
        except Exception:
            pass

    async def _run_pool(
        self,
        *,
        pool: list[PoolMember],
        retries: int,
        pool_name: str,
        virtual_model_id: str,
        session_id: str | None,
        send_fn,
        sticky: PoolMember | None = None,
        original_sticky_member: PoolMember | None = None,
        last_error: Exception | None = None,
        failure_state: dict | None = None,
    ) -> tuple[tuple[PoolMember, object] | None, Exception | None]:
        """在指定成员池内按统一 ErrorDecision 契约编排尝试与故障转移。"""
        attempts = max(retries, 1)
        tried_keys: set[tuple[int, str]] = set()
        # (port, model) → 该成员累计的 retry_same（408/5xx）次数。
        # 第一次允许同端点额外重试 1 次（不消耗 distinct member 次数），第二次起换端点。
        retry_same_counts: dict[tuple[int, str], int] = {}
        next_retry_member: PoolMember | None = None
        pending_sticky = sticky
        member_attempts = 0
        call_no = 0
        is_default = pool_name == "default"

        while True:
            if next_retry_member is not None:
                member = next_retry_member
                next_retry_member = None
                if self._is_tripped(member.port):
                    tried_keys.add(member.key)
                    continue
            else:
                if member_attempts >= attempts:
                    break
                member = None
                if pending_sticky is not None:
                    cand = pending_sticky
                    pending_sticky = None
                    if not self._is_tripped(cand.port) and cand.key not in tried_keys:
                        member = cand
                if member is None:
                    available = [m for m in self._available(pool) if m.key not in tried_keys]
                    if not available:
                        break
                    member = self._weighted_choice(available)
                member_attempts += 1

            call_no += 1
            was_sticky = False
            if is_default and session_id is not None:
                entry = self._sessions.get(self._session_key(virtual_model_id, session_id))
                was_sticky = entry is not None and entry.member == member

            start = self._clock()
            try:
                result = await send_fn(member, {"attempt": call_no, "pool": pool_name})
            except Exception as e:  # noqa: BLE001 - 成员失败即重试，非本引擎逻辑错误
                last_error = e
                if failure_state is not None:
                    failure_state["seen_statuses"].add(None)
                tried_keys.add(member.key)
                self.note_request(
                    member,
                    "err",
                    (self._clock() - start) * 1000,
                    error_type=type(e).__name__,
                    vm_id=virtual_model_id,
                )
                self._log_warning(
                    f"[aggregator] member request failed (pool={pool_name}): "
                    f"port={member.port} model={member.model} vm={virtual_model_id} "
                    f"attempt={call_no}: {type(e).__name__}: {e}"
                )
                continue

            latency_ms = (self._clock() - start) * 1000
            status_code = getattr(result, "status_code", None)

            # 2xx 永不读 body，直接视为成功
            if status_code is not None and 200 <= status_code < 300:
                tried_keys.add(member.key)
                self.note_request(
                    member,
                    "ok" if is_default else "degraded",
                    latency_ms,
                    vm_id=virtual_model_id,
                )
                if is_default and (not was_sticky or member != original_sticky_member):
                    self._set_sticky(virtual_model_id, session_id, member)
                return (member, result), last_error

            # 兼容注入裸字符串（str 且无 status_code）的测试替身：
            # 命中 quota_error → 熔断并故障转移；否则视为正常应答。
            if status_code is None and isinstance(result, str):
                if self.quota_error(result[:16384]):
                    decision = ErrorDecision(
                        http_status=402,
                        error_type="billing_error",
                        error_code="quota_text",
                        message=result[:300],
                        retry_after=None,
                        pool_action="trip_port_and_failover",
                        is_billing_quota=True,
                    )
                    tried_keys.add(member.key)
                    self.trip(member.port, decision.error_code)
                    self.note_request(
                        member, "err", latency_ms, error_type=decision.error_code, vm_id=virtual_model_id
                    )
                    last_error = RuntimeError(f"{decision.error_code} on port {member.port}")
                    self._record_decision(failure_state, decision)
                    await _discard_response(result)
                    continue
                tried_keys.add(member.key)
                self.note_request(
                    member,
                    "ok" if is_default else "degraded",
                    latency_ms,
                    vm_id=virtual_model_id,
                )
                if is_default and (not was_sticky or member != original_sticky_member):
                    self._set_sticky(virtual_model_id, session_id, member)
                return (member, result), last_error

            # 所有非 2xx（以及非字符串的 status_code=None 破损响应）读取有界错误体（<=16KB，非 SSE）
            body_text = await self._read_error_body_text(result)
            decision = classify_error(
                status_code,
                body_text,
                headers=getattr(result, "headers", None),
                quota_patterns=self._quota_patterns,
            )

            # A. 欠费/配额耗尽：仅 is_billing_quota=True 时熔断端口 + 换端点
            if decision.pool_action == "trip_port_and_failover":
                tried_keys.add(member.key)
                if decision.is_billing_quota:
                    self.trip(member.port, decision.error_code)
                self.note_request(
                    member, "err", latency_ms, error_type=decision.error_code, vm_id=virtual_model_id
                )
                last_error = RuntimeError(f"{decision.error_code} on port {member.port}")
                self._record_decision(failure_state, decision)
                await _discard_response(result)
                continue

            # B. 立即换端点（400/401/403/429/504/524/529/None->502），绝不熔断
            if decision.pool_action == "failover_immediately":
                tried_keys.add(member.key)
                self.note_request(
                    member, "err", latency_ms, error_type=decision.error_code, vm_id=virtual_model_id
                )
                last_error = RuntimeError(f"{decision.error_code} on port {member.port}")
                self._record_decision(failure_state, decision)
                await _discard_response(result)
                continue

            # C. 408/500/502/503：同端点额外重试 1 次（不消耗 distinct 次数），仍失败才换端点
            if decision.pool_action == "retry_same_then_failover":
                count = retry_same_counts.get(member.key, 0) + 1
                retry_same_counts[member.key] = count
                if count == 1:
                    next_retry_member = member
                    self.note_request(
                        member,
                        "err",
                        latency_ms,
                        error_type=f"{status_code}_transient",
                        vm_id=virtual_model_id,
                    )
                    self._record_decision(failure_state, decision)
                    await _discard_response(result)
                    if self._retry_backoff_s > 0:
                        await self._sleep_fn(self._retry_backoff_s)
                    continue
                tried_keys.add(member.key)
                persistent_label = f"{status_code}_persistent" if status_code == 408 else "5xx_persistent"
                self.note_request(
                    member, "err", latency_ms, error_type=persistent_label, vm_id=virtual_model_id
                )
                last_error = RuntimeError(f"{persistent_label} on port {member.port}")
                self._record_decision(failure_state, decision)
                await _discard_response(result)
                continue

            # D. pass_through（404 / context_length_exceeded / 413 / 422 / unclassified）
            tried_keys.add(member.key)
            # 404 在异构池内若有其他未尝试且可用的成员（且仍有尝试配额），先换端点再透传
            if status_code == 404 and member_attempts < attempts:
                has_other_untried = any(m.key not in tried_keys for m in self._available(pool))
                if has_other_untried:
                    self.note_request(
                        member,
                        "err",
                        latency_ms,
                        error_type="404_not_found",
                        vm_id=virtual_model_id,
                    )
                    last_error = RuntimeError(f"404 on port {member.port} model {member.model}")
                    self._record_decision(failure_state, decision)
                    await _discard_response(result)
                    continue

            if decision.error_code == "unclassified":
                self._log_warning(
                    f"[aggregator] unclassified failure: port={member.port} "
                    f"model={member.model} status={status_code} "
                    f"body_prefix={body_text[:200]!r}"
                )
            self.note_request(
                member, "err", latency_ms, error_type=decision.error_code, vm_id=virtual_model_id
            )
            return (member, result), last_error

        return None, last_error

    async def route_request(self, virtual_model_id: str, session_id: str | None, send_fn):
        vm = self._require_vm(virtual_model_id)
        sticky = self._get_sticky(virtual_model_id, session_id)
        failure_state: dict = {
            "last_decision": None,
            "min_retry_after": None,
            "seen_statuses": set(),
        }
        found, last_error = await self._run_pool(
            pool=vm.default_pool,
            retries=vm.default_retries,
            pool_name="default",
            virtual_model_id=virtual_model_id,
            session_id=session_id,
            send_fn=send_fn,
            sticky=sticky,
            original_sticky_member=sticky,
            failure_state=failure_state,
        )
        if found is not None:
            return found

        if vm.fallback_pool:
            found, last_error = await self._run_pool(
                pool=vm.fallback_pool,
                retries=vm.fallback_retries,
                pool_name="fallback",
                virtual_model_id=virtual_model_id,
                session_id=session_id,
                send_fn=send_fn,
                last_error=last_error,
                failure_state=failure_state,
            )
            if found is not None:
                return found

        seen = failure_state["seen_statuses"]
        last_decision = failure_state["last_decision"]
        uniform_status = (
            len(seen) == 1
            and next(iter(seen)) is not None
            and last_decision is not None
        )
        raise AllPoolsExhausted(
            f"虚拟模型 {virtual_model_id!r} 默认池与降级池均失败",
            last_error=last_error,
            last_decision=last_decision,
            retry_after=failure_state["min_retry_after"],
            uniform_status=uniform_status,
        )

    # ─── 统计 ───

    @staticmethod
    def _is_sse_non_error(result) -> bool:
        status_code = getattr(result, "status_code", None)
        if isinstance(status_code, int) and not isinstance(status_code, bool) and status_code >= 400:
            return False
        headers = getattr(result, "headers", None)
        if headers is None:
            return False
        ct = ""
        if hasattr(headers, "get"):
            ct = headers.get("content-type", "") or headers.get("Content-Type", "")
        if not ct and hasattr(headers, "items"):
            for k, v in headers.items():
                if str(k).lower() == "content-type":
                    ct = v
                    break
        return "text/event-stream" in str(ct).lower()

    @staticmethod
    async def _read_error_body_text(result, max_bytes: int = 16384) -> str:
        """异步读取非 2xx 错误响应体文本。

        仅在非 text/event-stream 或 status_code >= 400 时读取，绝不消费 2xx/<400 SSE 流。
        """
        if isinstance(result, str):
            return result[:max_bytes]
        if AggregatorEngine._is_sse_non_error(result):
            return ""
        aread = getattr(result, "aread", None)
        if callable(aread) and getattr(result, "_content", None) is None:
            try:
                raw = await aread()
                if isinstance(raw, bytes):
                    return raw[:max_bytes].decode("utf-8", errors="replace")
                if isinstance(raw, str):
                    return raw[:max_bytes]
            except Exception:
                return ""
        return AggregatorEngine._extract_body_text(result)[:max_bytes]

    @staticmethod
    def _extract_body_text(result) -> str:
        """提取响应文本用于配额检测（同步兜底）。"""
        if isinstance(result, str):
            return result
        if AggregatorEngine._is_sse_non_error(result):
            return ""
        try:
            text = getattr(result, "text", None)
            if text is None:
                return str(result)
            return text if isinstance(text, str) else str(text)
        except Exception:
            return ""

    def note_request(
        self,
        member: PoolMember,
        outcome: str,
        latency_ms: float,
        error_type: str | None = None,
        *,
        vm_id: str | None = None,
    ) -> None:
        stat_vm = vm_id or ""
        stats = self._stats.setdefault((stat_vm, member.port, member.model), MemberStats())
        stats.requests += 1
        if outcome == "ok":
            stats.ok += 1
        elif outcome == "degraded":
            stats.degraded += 1
        else:
            stats.err += 1
            if error_type is not None:
                stats.error_types[error_type] = stats.error_types.get(error_type, 0) + 1
        stats.latency_sum_ms += latency_ms
        stats.latency_count += 1

        # 旁路：同步累加进 server._AGGREGATOR_ACCUM（异常绝不影响主链路；与 server._bump_model_stats 同风格）
        try:
            import server as _srv
            try:
                _srv._bump_aggregator_usage(
                    vm_id,
                    member.port,
                    member.model,
                    outcome,
                    error_type,
                    latency_ms=latency_ms,
                )
            except TypeError:
                _srv._bump_aggregator_usage(vm_id, member.port, member.model, outcome, error_type)
        except Exception:
            pass

    def session_stats(self) -> dict:
        hit_rate = self._session_hits / self._session_lookups if self._session_lookups else 0.0
        return {
            "cache_size": len(self._sessions),
            "hits": self._session_hits,
            "lookups": self._session_lookups,
            "hit_rate": hit_rate,
        }

    def get_stats(self) -> dict:
        per_vm = {}
        for vm_id, vm in self._models.items():
            members_stats = {}
            for m in vm.default_pool + vm.fallback_pool:
                s = self._stats.get((vm_id, m.port, m.model))
                if s is None:
                    s = self._stats.get(("", m.port, m.model))
                if s is not None:
                    members_stats[f"{m.port}:{m.model}"] = s.as_dict()
            per_vm[vm_id] = members_stats
        uptime_seconds = self._clock() - self._started_at
        return {
            "virtual_models": per_vm,
            "session": self.session_stats(),
            "breakers": {port: {"state": b.state, "reason": b.reason, "tripped_at": b.tripped_at} for port, b in self._breakers.items()},
            "started_at": self._started_at,
            "uptime_seconds": uptime_seconds,
        }
