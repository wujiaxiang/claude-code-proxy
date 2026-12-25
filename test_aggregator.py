"""AggregatorEngine 单元测试（脚本式，无 pytest）。
用法: python test_aggregator.py
"""
import asyncio
import contextlib
import random
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gateways.aggregator.engine import AggregatorEngine, AllPoolsExhausted  # noqa: E402

passed = 0
failed = 0


def fake_response(status_code, text='{"error":"x"}', content_type="application/json"):
    """最小 httpx.Response 替身。

    engine.route_request 只访问三个属性：status_code / headers（.get("content-type")）
    / text。headers 必须是 dict 且 content-type 不能含 text/event-stream，
    否则 _extract_body_text 提前返回 "" —— 会让文本兜底与 unclassified 日志的
    body_prefix 失真。
    """
    return types.SimpleNamespace(
        status_code=status_code, headers={"content-type": content_type}, text=text
    )


def spy_trip(eng):
    """把 eng.trip 换成"记录 + 调用原实现"的包装，返回记录列表。

    保留真实熔断行为（端口确实被摘除，后续路由行为真实），同时可断言调用次数。
    断言"未熔断"时用 len(calls) == 0，比只验证换端点有真实验证力。
    """
    calls = []
    orig = eng.trip

    def wrapper(port, reason):
        calls.append((port, reason))
        return orig(port, reason)

    eng.trip = wrapper
    return calls


def two_member_target():
    """双成员默认池、无降级池的 target —— 便于确定性验证换端点/同端点重试。"""
    target = make_target()
    target["virtualModels"]["agg:pair"] = {
        "defaultPool": [
            {"port": 8082, "model": "pair-m1"},
            {"port": 8084, "model": "pair-m2"},
        ],
        "fallbackPool": [],
        "defaultRetries": 3,
        "fallbackRetries": 1,
    }
    return target


@contextlib.contextmanager
def capture_server_warnings():
    """捕获 engine.py `import server as _srv; _srv.logger.warning(...)` 的日志。

    engine 在 unclassified 分支里做函数内延迟导入，因此往 sys.modules 注入
    stub `server` 模块即可拦截；这样测试也不依赖 fastapi/litellm（系统 python3
    没装这些依赖，真去 import server 会 ModuleNotFoundError）。
    """
    warnings = []
    stub = types.ModuleType("server")
    setattr(  # noqa: B010 - ModuleType 无静态 logger 属性，动态注入是 stub 的常规做法
        stub,
        "logger",
        types.SimpleNamespace(
            warning=warnings.append,
            info=lambda *a, **k: None,
            debug=lambda *a, **k: None,
            error=lambda *a, **k: None,
        ),
    )
    saved = sys.modules.get("server")
    sys.modules["server"] = stub
    try:
        yield warnings
    finally:
        if saved is None:
            sys.modules.pop("server", None)
        else:
            sys.modules["server"] = saved


def make_target(**overrides):
    target = {
        "label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
        "poolDefaults": {"defaultRetries": 2, "fallbackRetries": 1, "sessionAffinityTtlSeconds": 3600,
                          "probeIntervalSeconds": 300, "weight": 1},
        "quotaErrorPatterns": ["insufficient credit", "quota exceeded", "余额不足",
                               r"credits? exhausted", r"\b402\b"],
        "virtualModels": {
            "agg:sonnet": {
                "defaultPool": [
                    {"port": 8082, "model": "claude-sonnet-5", "weight": 3},
                    {"port": 8084, "model": "deepseek-v4-pro", "weight": 2},
                    {"port": 8090, "model": "openrouter/auto"},
                ],
                "fallbackPool": [{"port": 8094, "model": "some-model"}],
                "defaultRetries": 3, "fallbackRetries": 1,
            },
            "agg:haiku": {
                "defaultPool": [{"port": 8082, "model": "claude-haiku-4.5"}],
                "fallbackPool": [],
            },
        },
    }
    target.update(overrides)
    return target


class FakeClock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, secs):
        self.t += secs


def test_weighted_distribution():
    """1000 次无 session pick，成员频率应与权重比例偏差 < ±10%。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(42))
    counts = {8082: 0, 8084: 0, 8090: 0}
    for i in range(1000):
        m = eng.pick_member("agg:sonnet", session_id=None)
        counts[m.port] += 1
    total_weight = 3 + 2 + 1
    for port, weight in ((8082, 3), (8084, 2), (8090, 1)):
        expected = 1000 * weight / total_weight
        actual = counts[port]
        deviation = abs(actual - expected) / expected
        assert deviation < 0.10, f"port {port} 偏差过大: expected~{expected}, actual={actual}"


def test_equal_pool_uniform():
    """平等池（无 weight）各成员被选频率大致均匀。"""
    target = make_target()
    target["virtualModels"]["agg:equal"] = {
        "defaultPool": [
            {"port": 8090, "model": "m1"},
            {"port": 8091, "model": "m2"},
            {"port": 8093, "model": "m3"},
        ],
        "fallbackPool": [],
    }
    eng = AggregatorEngine(target, rng=random.Random(7))
    counts = {8090: 0, 8091: 0, 8093: 0}
    for _ in range(900):
        m = eng.pick_member("agg:equal", session_id=None)
        counts[m.port] += 1
    expected = 300
    for port, actual in counts.items():
        deviation = abs(actual - expected) / expected
        assert deviation < 0.15, f"port {port} 不均匀: {actual}"


def test_session_affinity_sticky():
    """同 (vm, session) 连续 20 次 pick 返回同一成员。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(1))
    first = eng.pick_member("agg:sonnet", session_id="sess-A")
    for _ in range(19):
        m = eng.pick_member("agg:sonnet", session_id="sess-A")
        assert m.key == first.key, f"会话粘性丢失: {m.key} != {first.key}"


def test_session_ttl_expiry():
    """TTL 过期后可重新选择（不保证不同，但不再走缓存路径）。"""
    clock = FakeClock(1000.0)
    eng = AggregatorEngine(make_target(), clock=clock, rng=random.Random(1))
    first = eng.pick_member("agg:sonnet", session_id="sess-B")
    clock.advance(3601)
    stats_before = eng.session_stats()
    eng.pick_member("agg:sonnet", session_id="sess-B")
    stats_after = eng.session_stats()
    # lookups 增加了但缓存已过期被清除重建
    assert stats_after["lookups"] == stats_before["lookups"] + 1


def test_trip_removes_port_from_all_vms():
    """quota 文本触发熔断；该端口从所有虚拟模型池中消失。429 文本不触发。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(1))
    assert not eng.quota_error("HTTP 429 rate_limit_exceeded: too_many_requests")
    assert not eng.quota_error("google.api_core.exceptions.ResourceExhausted")
    assert not eng.quota_error("rate_limit_error: please retry")
    assert eng.quota_error("Error: insufficient credit balance")
    assert eng.quota_error("quota exceeded for this month")
    assert eng.quota_error("余额不足，请充值")

    eng.trip(8082, "quota_error")
    tripped = eng.tripped_ports()
    assert 8082 in tripped and tripped[8082].state == "tripped"

    for _ in range(50):
        m = eng.pick_member("agg:sonnet", session_id=None)
        assert m.port != 8082, "熔断端口不应被选中 (agg:sonnet)"
    try:
        eng.pick_member("agg:haiku", session_id=None)
        raise AssertionError("agg:haiku 唯一成员在 8082，应无可用成员抛错")
    except ValueError:
        pass


def test_probe_recovery():
    """trip 后经过 probeIntervalSeconds → probe_due_ports 返回该端口；
    record_probe_result(ok=True) 恢复；ok=False 保持 tripped。"""
    clock = FakeClock(1000.0)
    eng = AggregatorEngine(make_target(), clock=clock, rng=random.Random(1))
    eng.trip(8082, "quota_error")
    assert eng.probe_due_ports() == []
    clock.advance(300)
    due = eng.probe_due_ports()
    assert due == [8082]
    assert eng.tripped_ports()[8082].state == "probing"

    eng.record_probe_result(8082, ok=False)
    assert eng.tripped_ports()[8082].state == "tripped"

    clock.advance(300)
    due2 = eng.probe_due_ports()
    assert due2 == [8082]
    eng.record_probe_result(8082, ok=True)
    assert 8082 not in eng.tripped_ports()
    m = eng.pick_member("agg:haiku", session_id=None)
    assert m.port == 8082


async def test_route_request_default_success():
    eng = AggregatorEngine(make_target(), rng=random.Random(1))

    async def send_fn(member, info):
        return "ok response body"

    member, result = await eng.route_request("agg:sonnet", session_id="s1", send_fn=send_fn)
    assert result == "ok response body"
    assert member.port in (8082, 8084, 8090)


async def test_route_request_fallback_success():
    eng = AggregatorEngine(make_target(), rng=random.Random(1))

    async def send_fn(member, info):
        if info["pool"] == "default":
            raise RuntimeError("connection failed")
        return "fallback ok"

    member, result = await eng.route_request("agg:sonnet", session_id=None, send_fn=send_fn)
    assert member.port == 8094
    assert result == "fallback ok"
    stats = eng.get_stats()
    fb_stats = stats["virtual_models"]["agg:sonnet"]["8094:some-model"]
    assert fb_stats["degraded"] == 1


async def test_route_request_all_pools_exhausted():
    eng = AggregatorEngine(make_target(), rng=random.Random(1))

    async def send_fn(member, info):
        raise RuntimeError("always fails")

    try:
        await eng.route_request("agg:sonnet", session_id=None, send_fn=send_fn)
        raise AssertionError("应抛 AllPoolsExhausted")
    except AllPoolsExhausted as e:
        assert e.last_error is not None


async def test_route_request_no_fallback_pool_raises():
    eng = AggregatorEngine(make_target(), rng=random.Random(1))

    async def send_fn(member, info):
        raise RuntimeError("fails")

    try:
        await eng.route_request("agg:haiku", session_id=None, send_fn=send_fn)
        raise AssertionError("agg:haiku 无降级池，应直接抛 AllPoolsExhausted")
    except AllPoolsExhausted:
        pass


def test_reload_preserves_state_clears_removed_ports():
    eng = AggregatorEngine(make_target(), rng=random.Random(1))
    eng.pick_member("agg:sonnet", session_id="keep-me")
    eng.trip(8090, "quota_error")
    assert 8090 in eng.tripped_ports()

    # 同配置 reload 两次：状态保留
    eng.reload(make_target())
    eng.reload(make_target())
    assert 8090 in eng.tripped_ports(), "同配置 reload 后熔断状态应保留"
    assert ("agg:sonnet", "keep-me") in eng._sessions, "会话缓存应保留"

    # 移除 8090 的配置 → 其熔断状态应被清除
    target2 = make_target()
    target2["virtualModels"]["agg:sonnet"]["defaultPool"] = [
        {"port": 8082, "model": "claude-sonnet-5", "weight": 3},
        {"port": 8084, "model": "deepseek-v4-pro", "weight": 2},
    ]
    eng.reload(target2)
    assert 8090 not in eng.tripped_ports(), "端口被移除后熔断状态应清除"


def test_multi_vm_isolation():
    """两虚拟模型共享端口 8082；隔离性验证。"""
    target = make_target()
    target["virtualModels"]["agg:opus"] = {
        "defaultPool": [{"port": 8082, "model": "claude-opus-4.8"}],
        "fallbackPool": [],
    }
    eng = AggregatorEngine(target, rng=random.Random(3))

    # (a) agg:sonnet 请求永不返回 agg:opus 专属 model 名
    for _ in range(30):
        m = eng.pick_member("agg:sonnet", session_id=None)
        assert m.model != "claude-opus-4.8"

    # (b) 同 session_id 在两虚拟模型下各建独立粘性条目
    m_sonnet = eng.pick_member("agg:sonnet", session_id="shared-sess")
    m_opus = eng.pick_member("agg:opus", session_id="shared-sess")
    assert eng.pick_member("agg:sonnet", session_id="shared-sess").key == m_sonnet.key
    assert eng.pick_member("agg:opus", session_id="shared-sess").key == m_opus.key
    assert m_opus.port == 8082 and m_opus.model == "claude-opus-4.8"

    # (c) trip(8082) → agg:sonnet 与 agg:opus 都失去 8082；agg:haiku 独立于此(它本身唯一端口就是8082)
    #     用一个不引用 8082 的虚拟模型验证不受影响
    target["virtualModels"]["agg:untouched"] = {
        "defaultPool": [{"port": 8093, "model": "unrelated-model"}],
        "fallbackPool": [],
    }
    eng.reload(target)
    eng.trip(8082, "quota_error")
    for _ in range(20):
        m = eng.pick_member("agg:sonnet", session_id=None)
        assert m.port != 8082
    try:
        eng.pick_member("agg:opus", session_id=None)
        raise AssertionError("agg:opus 唯一成员在 8082，应抛错")
    except ValueError:
        pass
    m_unrelated = eng.pick_member("agg:untouched", session_id=None)
    assert m_unrelated.port == 8093, "未引用 8082 的虚拟模型不应受影响"


async def test_unknown_virtual_model_raises():
    eng = AggregatorEngine(make_target(), rng=random.Random(1))
    try:
        eng.pick_member("agg:does-not-exist", session_id=None)
        raise AssertionError("应抛 ValueError")
    except ValueError:
        pass
    try:
        async def send_fn(member, info):
            return "x"

        await eng.route_request("agg:nope", session_id=None, send_fn=send_fn)
        raise AssertionError("应抛 ValueError")
    except ValueError:
        pass


def test_empty_default_pool_raises_on_construct():
    target = make_target()
    target["virtualModels"]["agg:broken"] = {"defaultPool": [], "fallbackPool": []}
    try:
        AggregatorEngine(target)
        raise AssertionError("空 defaultPool 应抛 ValueError")
    except ValueError:
        pass


def test_classify_failure_status_codes():
    """classify_failure 三层判定：状态码优先于文本，2xx 绝不文本兜底。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(1))

    # 已知状态码直接返回映射分类（400/401/403 属瞬时故障 → 只换端点，不熔断）
    assert eng.classify_failure(401, "", lambda t: False) == "retry_other"
    assert eng.classify_failure(500, "", lambda t: False) == "retry_same"
    assert eng.classify_failure(400, "", lambda t: False) == "retry_other"
    assert eng.classify_failure(403, "", lambda t: False) == "retry_other"
    assert eng.classify_failure(402, "", lambda t: False) == "retry_other_or_fallback"

    # 关键回归：2xx 即使 body 命中配额文本也绝不判定为熔断/重试
    assert eng.classify_failure(200, "insufficient credit", lambda t: True) == "success"

    # None 状态码（无状态码信号）→ 文本兜底：命中配额词 → retry_other_or_fallback
    assert eng.classify_failure(None, "insufficient credit", lambda t: True) == "retry_other_or_fallback"
    # None 状态码且文本未命中 → 安全默认 success
    assert eng.classify_failure(None, "", lambda t: False) == "success"

    # 未知状态码且非 2xx → 文本兜底
    assert eng.classify_failure(418, "", lambda t: False) == "unclassified"
    assert eng.classify_failure(418, "insufficient credit", lambda t: True) == "retry_other_or_fallback"


async def _assert_auth_class_trips_and_fails_over(status_code, expected_reason):
    """402 欠费专用编排：首个端点返回 402 → 熔断 + 换端点成功。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return fake_response(status_code, '{"error":"denied"}')
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)

    first_port = calls[0]
    assert len(calls) == 2, f"应换端点重试一次，实际尝试 {calls}"
    assert member.port != first_port, f"应换到另一个端口，仍是 {member.port}"
    assert getattr(result, "status_code", None) == 200

    # 熔断确实发生，且 reason 正确
    assert tripped == [(first_port, expected_reason)], f"熔断记录不符: {tripped}"
    breakers = eng.tripped_ports()
    assert first_port in breakers, f"端口 {first_port} 应被熔断"
    assert breakers[first_port].state == "tripped"
    assert breakers[first_port].reason == expected_reason
    # 未失败的端口不应被熔断
    assert member.port not in breakers, "成功端口不应被熔断"

    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    failed_key = next(k for k in stats if k.startswith(f"{first_port}:"))
    assert stats[failed_key]["error_types"].get(expected_reason, 0) >= 1


async def _assert_transient_class_fails_over_without_tripping(status_code, expected_reason):
    """400/401/403 瞬时故障编排：换端点成功，但**全程绝不熔断**。

    2026-09-28 收窄熔断后的关键回归：瞬时故障（客户端体/凭据/WAF 拦截）只该换端点，
    熔断会把该端口从它服务的所有虚拟模型里一起摘掉 300s。
    """
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return fake_response(status_code, '{"error":"denied"}')
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)

    first_port = calls[0]
    assert len(calls) == 2, f"应换端点重试一次，实际尝试 {calls}"
    assert member.port != first_port, f"应换到另一个端口，仍是 {member.port}"
    assert getattr(result, "status_code", None) == 200

    # 核心断言：trip 全程未被调用
    assert len(tripped) == 0, f"{status_code} 属瞬时故障，绝不应触发熔断，却发生了 {tripped}"
    assert eng.tripped_ports() == {}, f"{status_code} 后不应有任何端口处于熔断态"

    # 失败仍要留统计，便于 dashboard 观测
    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    failed_key = next(k for k in stats if k.startswith(f"{first_port}:"))
    assert stats[failed_key]["error_types"].get(expected_reason, 0) >= 1


async def test_route_request_401_fails_over_without_tripping():
    """401 凭据失效 → 换端点重试，但不熔断（凭据可能已自动刷新/属瞬时）。"""
    await _assert_transient_class_fails_over_without_tripping(401, "401_auth")


async def test_route_request_402_triggers_fallback_and_trip():
    """402 欠费 → 熔断该端口（reason=402_billing）并换到池内另一端点。"""
    await _assert_auth_class_trips_and_fails_over(402, "402_billing")


async def test_route_request_403_fails_over_without_tripping():
    """403 禁止/WAF 拦截 → 换端点重试，但不熔断（8093 实测为 WAF 瞬时拦截）。"""
    await _assert_transient_class_fails_over_without_tripping(403, "403_forbidden")


async def test_route_request_429_fails_over_without_tripping():
    """关键回归：429 限流立刻换端点，但全程绝不熔断。

    429 会自行恢复；trip 会摘除端口 300s，误伤共享该端口的其他虚拟模型/会话。
    """
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return fake_response(429, '{"error":"rate_limit_exceeded"}')
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)

    # 核心断言：trip 全程未被调用
    assert len(tripped) == 0, f"429 绝不应触发熔断，却发生了 {tripped}"
    assert eng.tripped_ports() == {}, "429 后不应有任何端口处于熔断态"

    # 换端点确实发生
    assert len(calls) == 2, f"429 应立刻换端点，实际尝试 {calls}"
    assert calls[0] != calls[1], "第二次尝试应是另一个端口"
    assert member.port == calls[1]
    assert getattr(result, "status_code", None) == 200

    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    limited_key = next(k for k in stats if k.startswith(f"{calls[0]}:"))
    assert stats[limited_key]["error_types"].get("429_rate_limit", 0) >= 1, (
        f"应记录 429_rate_limit，实际 {stats[limited_key]['error_types']}"
    )


async def test_route_request_5xx_retries_same_then_fails_over_without_tripping():
    """关键回归：5xx 先同端点重试 1 次，仍失败才换端点；全程绝不熔断。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []

    async def send_fn(member, info):
        calls.append(member.port)
        return fake_response(500, '{"error":"internal server error"}')

    try:
        await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
        raise AssertionError("全部 500 且无降级池，应抛 AllPoolsExhausted")
    except AllPoolsExhausted:
        pass

    # 核心断言：trip 全程未被调用
    assert len(tripped) == 0, f"5xx 绝不应触发熔断，却发生了 {tripped}"
    assert eng.tripped_ports() == {}, "5xx 后不应有任何端口处于熔断态"

    # 同端点重试 1 次 → 第 1、2 次尝试是同一端口，第 3 次换端点
    first_port = calls[0]
    assert calls[0] == calls[1], f"5xx 首次应同端点重试，实际 {calls}"
    assert calls.count(first_port) == 2, f"同一端口应被尝试 2 次，实际 {calls}"
    assert calls[2] != first_port, f"第二次失败后应换端点，实际 {calls}"

    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    failed_key = next(k for k in stats if k.startswith(f"{first_port}:"))
    error_types = stats[failed_key]["error_types"]
    assert error_types.get("500_transient", 0) >= 1, f"应记录 500_transient，实际 {error_types}"
    assert error_types.get("5xx_persistent", 0) >= 1, f"应记录 5xx_persistent，实际 {error_types}"


async def test_route_request_400_fallback_to_other_endpoint():
    """400 客户端错误 → 换端点重试成功，且不熔断（瞬时故障不摘端口）。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []
    bad_request = fake_response(400, '{"error":"invalid request body"}')

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return bad_request
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)

    first_port = calls[0]
    assert len(calls) == 2, f"应换端点重试一次，实际尝试 {calls}"
    assert member.port != first_port, f"应换到另一个端口，仍是 {member.port}"
    assert getattr(result, "status_code", None) == 200

    # 瞬时故障不熔断
    assert len(tripped) == 0, f"400 属瞬时故障，绝不应触发熔断，却发生了 {tripped}"
    assert eng.tripped_ports() == {}
    assert member.port not in eng.tripped_ports(), "成功端口不应被熔断"

    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    failed_key = next(k for k in stats if k.startswith(f"{first_port}:"))
    assert stats[failed_key]["error_types"].get("400_client_error", 0) >= 1


async def test_route_request_quota_text_trips_port():
    """关键回归：配额耗尽文本（欠费语义）才熔断端口——收窄熔断后的唯一文本入口。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            # 418 不在状态码映射表 → 走文本兜底，命中配额词
            return fake_response(418, '{"error":"insufficient credit balance"}')
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)

    first_port = calls[0]
    assert getattr(result, "status_code", None) == 200
    assert member.port != first_port
    assert tripped == [(first_port, "quota_text")], f"配额文本应熔断，实际 {tripped}"
    breakers = eng.tripped_ports()
    assert first_port in breakers and breakers[first_port].state == "tripped"
    assert breakers[first_port].reason == "quota_text"


async def test_route_request_unclassified_status_logs_warning():
    """未知状态码（418）且 body 无配额词 → 透传 + 打一条 WARNING 日志。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []
    teapot = fake_response(418, '{"detail":"i am a teapot"}')

    async def send_fn(member, info):
        calls.append(member.port)
        return teapot

    with capture_server_warnings() as warnings:
        member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)

    assert len(calls) == 1, f"unclassified 不应重试，实际尝试 {calls}"
    assert result is teapot, "unclassified 应原样返回上游响应对象"
    assert len(tripped) == 0, f"unclassified 不应熔断，却发生了 {tripped}"
    assert eng.tripped_ports() == {}

    assert len(warnings) == 1, f"应打且仅打一条 WARNING，实际 {warnings}"
    msg = warnings[0]
    assert "unclassified" in msg, f"日志应含 'unclassified'：{msg}"
    assert "418" in msg, f"日志应含状态码 418：{msg}"
    assert str(member.port) in msg, f"日志应含端口号：{msg}"

    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    key = next(k for k in stats if k.startswith(f"{member.port}:"))
    assert stats[key]["error_types"].get("unclassified", 0) >= 1


async def test_sticky_member_failure_retries_same_endpoint_first():
    """粘性成员遇 5xx：先同端点重试，仍失败才换端点，成功后粘性重新生根。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    session_id = "sticky-5xx"

    # 第一轮：无粘性 → 成功并在端口 A 生根
    round1 = []

    async def send_ok(member, info):
        round1.append(member.port)
        return fake_response(200, '{"ok":true}')

    member_a, _ = await eng.route_request("agg:pair", session_id, send_ok)
    port_a = member_a.port
    assert len(round1) == 1 and round1[0] == port_a
    port_b = 8084 if port_a == 8082 else 8082

    # 第二轮：粘性命中 A，A 持续 500 → 同端点重试 → 换到 B 成功
    round2 = []

    async def send_a_fails(member, info):
        round2.append(member.port)
        if member.port == port_a:
            return fake_response(500, '{"error":"internal"}')
        return fake_response(200, '{"ok":true}')

    member2, _ = await eng.route_request("agg:pair", session_id, send_a_fails)
    assert round2[0] == port_a, f"应优先打粘性成员 {port_a}，实际 {round2}"
    assert round2[:2] == [port_a, port_a], f"粘性成员 5xx 应同端点重试，实际 {round2}"
    assert round2.count(port_a) == 2, f"A 应被尝试 2 次，实际 {round2}"
    assert member2.port == port_b, f"应换到端口 B={port_b}，实际 {member2.port}"
    assert len(tripped) == 0, f"5xx 全程不应熔断，却发生了 {tripped}"

    # 第三轮：粘性已重新生根到 B → 第一次尝试就是 B
    round3 = []

    async def send_ok3(member, info):
        round3.append(member.port)
        return fake_response(200, '{"ok":true}')

    member3, _ = await eng.route_request("agg:pair", session_id, send_ok3)
    assert round3 == [port_b], f"粘性应重新生根到 B={port_b}，实际 {round3}"
    assert member3.port == port_b


async def test_sticky_member_failover_reanchors_new_sticky():
    """粘性成员被熔断（402）后换到 B 成功 → 粘性确定性重新生根到 B。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(3))
    session_id = "sticky-402"

    # 第一轮：粘性 miss → 在 A 生根
    round1 = []

    async def send_ok(member, info):
        round1.append(member.port)
        return fake_response(200, '{"ok":true}')

    member_a, _ = await eng.route_request("agg:pair", session_id, send_ok)
    port_a = member_a.port
    port_b = 8084 if port_a == 8082 else 8082

    # 第二轮：粘性命中 A，A 返回 402 → 熔断 A → 换 B 成功
    round2 = []
    tripped = spy_trip(eng)

    async def send_a_402(member, info):
        round2.append(member.port)
        if member.port == port_a:
            return fake_response(402, '{"error":"payment required"}')
        return fake_response(200, '{"ok":true}')

    member2, _ = await eng.route_request("agg:pair", session_id, send_a_402)
    assert round2[0] == port_a, f"应优先打粘性成员 {port_a}，实际 {round2}"
    assert round2 == [port_a, port_b], f"402 应立刻换端点，实际 {round2}"
    assert member2.port == port_b
    assert tripped == [(port_a, "402_billing")], f"A 应因 402_billing 熔断，实际 {tripped}"
    assert eng.tripped_ports()[port_a].state == "tripped"

    # 第三轮：同 session 直接命中 B（不重新随机选择）
    round3 = []

    async def send_ok3(member, info):
        round3.append(member.port)
        return fake_response(200, '{"ok":true}')

    member3, _ = await eng.route_request("agg:pair", session_id, send_ok3)
    assert round3[0] == port_b, f"第三轮第一个尝试就应是 B={port_b}，实际 {round3}"
    assert round3 == [port_b], f"粘性命中应只尝试一次，实际 {round3}"
    assert member3.port == port_b


async def test_200_response_with_quota_keyword_in_body_is_never_tripped():
    """端到端关键回归：200 响应体里出现配额词（正常对话内容）绝不误判熔断。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []
    ok_with_keyword = fake_response(200, '{"content":"insufficient credit balance"}')

    # 前置确认：该文本确实命中配额模式，所以本测试验证的是状态码优先级而非文本不匹配
    assert eng.quota_error("insufficient credit balance"), "测试前提：该文本应命中配额模式"

    async def send_fn(member, info):
        calls.append(member.port)
        return ok_with_keyword

    member, result = await eng.route_request("agg:pair", session_id="quota-text", send_fn=send_fn)

    assert len(calls) == 1, f"200 应一次成功，实际尝试 {calls}"
    assert result is ok_with_keyword, "应原样返回该 200 响应对象"
    # 核心断言：trip 全程未被调用
    assert len(tripped) == 0, f"200 响应绝不应熔断，却发生了 {tripped}"
    assert eng.tripped_ports() == {}, "不应有任何端口处于熔断态"

    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    key = next(k for k in stats if k.startswith(f"{member.port}:"))
    assert stats[key]["ok"] >= 1, f"应记 ok，实际 {stats[key]}"
    assert stats[key]["err"] == 0, f"不应记 err，实际 {stats[key]}"
    assert stats[key]["error_types"] == {}, f"不应有错误分类，实际 {stats[key]['error_types']}"

    # 该保证由两道独立防线共同提供，逐一钉死（只测其中一道会让另一道回归时静默通过）：
    # 防线 1 —— 惰性 body 读取：2xx 时 route_request 根本不读 body。
    #           探针放在响应对象的 .text 属性上（engine 读 body 的唯一途径），
    #           这样断言的是"有没有碰 body"这个直接可观测事实，而不是下游副作用。
    probe_eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    probe_tripped = spy_trip(probe_eng)
    text_reads = []

    class _BodyReadProbe:
        status_code = 200
        headers = {"content-type": "application/json"}

        @property
        def text(self):
            text_reads.append(True)
            return '{"content":"insufficient credit balance"}'

    probed_response = _BodyReadProbe()

    async def send_ok(member_, info):
        return probed_response

    _, probe_result = await probe_eng.route_request("agg:pair", session_id=None, send_fn=send_ok)
    assert probe_result is probed_response
    assert text_reads == [], f"2xx 响应不应读取 body，实际读了 {len(text_reads)} 次"
    assert len(probe_tripped) == 0, f"2xx 不应熔断，却发生了 {probe_tripped}"

    # 防线 2 —— classify_failure 的状态码优先级：即便 body 被读出来并命中配额词，
    #           2xx 也必须判定 success（防止惰性读取策略未来放宽时静默回归）。
    assert probe_eng.classify_failure(200, "insufficient credit balance", lambda t: True) == "success"
    assert probe_eng.classify_failure(299, "quota exceeded", lambda t: True) == "success"


async def test_dedup_by_port_and_model_same_port():
    """同端口不同模型应按 (port, model) 去重；全部失败后停止循环不再重复打已失败成员。"""
    target = make_target()
    target["virtualModels"]["agg:sameport"] = {
        "defaultPool": [
            {"port": 8082, "model": "gpt-6.1-sol", "weight": 1000000},
            {"port": 8082, "model": "grok-4.7", "weight": 1},
        ],
        "fallbackPool": [],
        "defaultRetries": 5,
        "fallbackRetries": 1,
    }
    eng = AggregatorEngine(target, rng=random.Random(1))
    calls = []

    async def send_fn(member, info):
        calls.append(member.key)
        if member.model == "gpt-6.1-sol":
            return fake_response(401, '{"error":"bad token for sol"}')
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:sameport", session_id=None, send_fn=send_fn)
    assert calls[0] == (8082, "gpt-6.1-sol"), f"应先命中高权重模型，实际 {calls}"
    assert calls == [(8082, "gpt-6.1-sol"), (8082, "grok-4.7")], (
        f"同端口另一模型 grok-4.7 应被尝试，实际 {calls}"
    )
    assert member.key == (8082, "grok-4.7")
    assert getattr(result, "status_code", None) == 200

    # 当同端口所有模型都返回非 retry_same 错误（401）时，即使 defaultRetries=5 也只各试 1 次即止
    calls2 = []

    async def send_all_401(member, info):
        calls2.append(member.key)
        return fake_response(401, '{"error":"unauthorized"}')

    try:
        await eng.route_request("agg:sameport", session_id=None, send_fn=send_all_401)
        raise AssertionError("全部 401 应抛 AllPoolsExhausted")
    except AllPoolsExhausted:
        pass
    assert len(calls2) == 2 and set(calls2) == {(8082, "gpt-6.1-sol"), (8082, "grok-4.7")}, (
        f"全部成员耗尽后应停止循环，不应重复打已失败成员，实际 {calls2}"
    )


async def test_retry_same_bonus_does_not_starve_other_member_with_backoff():
    """defaultRetries=2 时 [A, B] 遇 A 两次 500：仍保留 1 次同端点重试，且不饿死 B，并触发 backoff。"""
    target = two_member_target()
    target["poolDefaults"]["retryBackoffMs"] = 50
    target["virtualModels"]["agg:pair"]["defaultRetries"] = 2

    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    eng = AggregatorEngine(target, rng=random.Random(1), sleep_fn=fake_sleep)
    tripped = spy_trip(eng)
    calls = []

    async def send_fn(member, info):
        calls.append(member.port)
        first = calls[0]
        if member.port == first:
            return fake_response(500, '{"error":"upstream 500"}')
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
    first_port = calls[0]
    other_port = 8084 if first_port == 8082 else 8082
    assert calls == [first_port, first_port, other_port], (
        f"应尝试 [A, A, B]，实际 {calls}"
    )
    assert member.port == other_port
    assert getattr(result, "status_code", None) == 200
    assert tripped == [], f"500 不应熔断，实际 {tripped}"
    assert sleeps == [0.05], f"同端点重试应触发 50ms backoff，实际 {sleeps}"

    # 验证 backoff 上限 5000ms
    target_cap = two_member_target()
    target_cap["poolDefaults"]["retryBackoffMs"] = 99999
    target_cap["virtualModels"]["agg:pair"]["defaultRetries"] = 2
    sleeps_cap = []

    async def fake_sleep_cap(sec):
        sleeps_cap.append(sec)

    eng_cap = AggregatorEngine(target_cap, rng=random.Random(1), sleep_fn=fake_sleep_cap)
    calls_cap = []

    async def send_cap(member, info):
        calls_cap.append(member.port)
        if member.port == calls_cap[0]:
            return fake_response(500, '{"error":"err"}')
        return fake_response(200, '{"ok":true}')

    await eng_cap.route_request("agg:pair", session_id=None, send_fn=send_cap)
    assert sleeps_cap == [5.0], f"retryBackoffMs 应上限 5000ms (5.0s)，实际 {sleeps_cap}"


async def test_400_over_capacity_default_and_fallback():
    """400 over capacity 在默认池与降级池均被识别为 400_over_capacity，立即换端点且不熔断。"""
    target = make_target()
    target["virtualModels"]["agg:cap"] = {
        "defaultPool": [
            {"port": 8082, "model": "d1", "weight": 1000000},
            {"port": 8084, "model": "d2", "weight": 1},
        ],
        "fallbackPool": [
            {"port": 8093, "model": "f1", "weight": 1000000},
            {"port": 8094, "model": "f2", "weight": 1},
        ],
        "defaultRetries": 2,
        "fallbackRetries": 2,
    }
    sleeps = []

    async def fake_sleep(sec):
        sleeps.append(sec)

    eng = AggregatorEngine(target, rng=random.Random(1), sleep_fn=fake_sleep)
    tripped = spy_trip(eng)
    calls = []

    async def send_fn(member, info):
        calls.append((info["pool"], member.port, member.model))
        if info["pool"] == "default":
            return fake_response(400, '{"error":{"message":"Model is over capacity, please retry"}}')
        if member.port == 8093:
            return fake_response(400, '{"error":"Service over capacity"}')
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:cap", session_id=None, send_fn=send_fn)
    assert member.port == 8094 and getattr(result, "status_code", None) == 200
    assert calls == [
        ("default", 8082, "d1"),
        ("default", 8084, "d2"),
        ("fallback", 8093, "f1"),
        ("fallback", 8094, "f2"),
    ], f"默认池与降级池均应立刻换端点不重打同端点，实际 {calls}"
    assert sleeps == [], f"400 over capacity 不应同端点 sleep 重试，实际 {sleeps}"
    assert tripped == [], f"400 over capacity 不应熔断，实际 {tripped}"

    vm_stats = eng.get_stats()["virtual_models"]["agg:cap"]
    assert vm_stats["8082:d1"]["error_types"].get("429_rate_limit") == 1, vm_stats["8082:d1"]
    assert vm_stats["8084:d2"]["error_types"].get("429_rate_limit") == 1, vm_stats["8084:d2"]
    assert vm_stats["8093:f1"]["error_types"].get("429_rate_limit") == 1, vm_stats["8093:f1"]


async def test_unmapped_status_aread_only_response_trips_port():
    """未映射状态码（如 520）且响应对象仅支持 async aread() 时，应读错误体并触发配额熔断。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []

    class AsyncOnlyErrorResponse:
        status_code = 520
        headers = {"content-type": "application/json"}

        def __init__(self, payload: bytes):
            self._payload = payload
            self.aread_calls = 0
            self.closed = False

        @property
        def text(self):
            raise RuntimeError("ResponseNotRead: must call aread() first")

        async def aread(self):
            self.aread_calls += 1
            return self._payload

        async def aclose(self):
            self.closed = True

    err_resp = AsyncOnlyErrorResponse(b'{"error":"insufficient credit balance"}')
    sse_200 = AsyncOnlyErrorResponse(b'data: ok\n\n')
    sse_200.status_code = 200
    sse_200.headers = {"content-type": "text/event-stream"}

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return err_resp
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
    assert getattr(result, "status_code", None) == 200
    assert err_resp.aread_calls == 1, f"非 2xx 非 SSE 应调用 aread()，实际 {err_resp.aread_calls}"
    assert err_resp.closed is True
    assert tripped == [(calls[0], "quota_text")], f"应识别配额词并熔断，实际 {tripped}"

    # 2xx SSE 绝不调用 aread()
    body = await eng._read_error_body_text(sse_200)
    assert body == "" and sse_200.aread_calls == 0


async def test_transport_exception_error_type_and_408_persistent_label():
    """传输异常记录异常类名（如 TimeoutError）；408 持续失败记录 408_persistent。"""
    target = two_member_target()
    target["virtualModels"]["agg:pair"]["defaultRetries"] = 2

    async def noop_sleep(_):
        return None

    eng = AggregatorEngine(target, rng=random.Random(1), sleep_fn=noop_sleep)
    calls = []

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            raise TimeoutError("connect timed out")
        return fake_response(408, '{"error":"request timeout"}')

    try:
        await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
        raise AssertionError("应抛 AllPoolsExhausted")
    except AllPoolsExhausted:
        pass

    p1 = calls[0]
    p2 = calls[1]
    assert calls == [p1, p2, p2], f"预期 [p1(exc), p2(408), p2(408)]，实际 {calls}"
    vm_stats = eng.get_stats()["virtual_models"]["agg:pair"]
    k1 = next(k for k in vm_stats if k.startswith(f"{p1}:"))
    k2 = next(k for k in vm_stats if k.startswith(f"{p2}:"))
    assert vm_stats[k1]["error_types"].get("TimeoutError") == 1, vm_stats[k1]
    assert vm_stats[k2]["error_types"].get("408_transient") == 1, vm_stats[k2]
    assert vm_stats[k2]["error_types"].get("408_persistent") == 1, vm_stats[k2]
    assert "5xx_persistent" not in vm_stats[k2]["error_types"], vm_stats[k2]


async def test_404_heterogeneous_pool_failover_vs_single_member_passthrough():
    """多成员池 404 应先换未尝试成员；单成员池或全部 404 时透传 404 给客户端。"""
    target = two_member_target()
    target["virtualModels"]["agg:pair"]["defaultRetries"] = 2
    eng = AggregatorEngine(target, rng=random.Random(1))
    calls = []
    r404 = fake_response(404, '{"error":"model not found"}')

    async def send_failover(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return r404
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_failover)
    assert len(calls) == 2 and calls[0] != calls[1], f"404 应换到池内另一成员，实际 {calls}"
    assert getattr(result, "status_code", None) == 200

    # 两成员都 404 → 返回最后一个 404 给客户端
    eng2 = AggregatorEngine(target, rng=random.Random(1))
    calls2 = []
    r404_b = fake_response(404, '{"error":"still not found"}')

    async def send_all_404(member, info):
        calls2.append(member.port)
        return fake_response(404, '{"error":"not found"}') if len(calls2) == 1 else r404_b

    _, res2 = await eng2.route_request("agg:pair", session_id=None, send_fn=send_all_404)
    assert len(calls2) == 2 and res2 is r404_b

    # 单成员池 404 → 直接透传
    eng3 = AggregatorEngine(make_target(), rng=random.Random(1))
    calls3 = []
    single_404 = fake_response(404, '{"error":"single 404"}')

    async def send_single_404(member, info):
        calls3.append(member.port)
        return single_404

    _, res3 = await eng3.route_request("agg:haiku", session_id=None, send_fn=send_single_404)
    assert len(calls3) == 1 and res3 is single_404


def test_sessions_bounded_lru_and_expired_purge():
    """_sessions 受 poolDefaults.maxSessions 限制：LRU 淘汰最久未命中条目，且优先清理过期条目。"""
    clock = FakeClock(1000.0)
    target = make_target()
    target["poolDefaults"]["maxSessions"] = 3
    target["poolDefaults"]["sessionAffinityTtlSeconds"] = 100
    eng = AggregatorEngine(target, clock=clock, rng=random.Random(1))

    eng.pick_member("agg:sonnet", "s1")
    eng.pick_member("agg:sonnet", "s2")
    eng.pick_member("agg:sonnet", "s3")
    assert len(eng._sessions) == 3

    # 命中 s1 → s1 移至队尾，s2 成为最久未用
    eng.pick_member("agg:sonnet", "s1")
    eng.pick_member("agg:sonnet", "s4")
    assert len(eng._sessions) == 3
    assert ("agg:sonnet", "s2") not in eng._sessions, "最久未用的 s2 应被 LRU 淘汰"
    assert ("agg:sonnet", "s1") in eng._sessions
    assert ("agg:sonnet", "s3") in eng._sessions
    assert ("agg:sonnet", "s4") in eng._sessions

    # 过期优先清理：推进时间让 s1/s3/s4 过期前再续期 s3/s4
    clock.advance(60)
    eng._set_sticky("agg:sonnet", "s3", eng.pick_member("agg:sonnet", "s3"))
    eng._set_sticky("agg:sonnet", "s4", eng.pick_member("agg:sonnet", "s4"))
    clock.advance(50)  # s1 在 t=1100 过期，当前 t=1110；s3/s4 在 t=1160 过期
    eng.pick_member("agg:sonnet", "s5")
    assert len(eng._sessions) == 3
    assert ("agg:sonnet", "s1") not in eng._sessions, "过期条目应被优先清理"
    assert ("agg:sonnet", "s3") in eng._sessions
    assert ("agg:sonnet", "s4") in eng._sessions
    assert ("agg:sonnet", "s5") in eng._sessions


def test_reload_refreshes_sticky_removes_stale_and_prunes_stats():
    """reload() 更新粘性成员的 variant/weight，移除已删成员的粘性，并裁剪已删除成员/VM 的 _stats。"""
    target = make_target()
    eng = AggregatorEngine(target, rng=random.Random(1))
    m_haiku = eng.pick_member("agg:haiku", "sess-h")
    assert m_haiku.variant is None and m_haiku.weight == 1
    m_sonnet = eng.pick_member("agg:sonnet", "sess-s")
    eng.note_request(m_haiku, "ok", 10.0, vm_id="agg:haiku")
    eng.note_request(m_sonnet, "ok", 12.0, vm_id="agg:sonnet")

    # 1. 更新 haiku 的 variant/weight；从 sonnet 移除被粘性的成员
    target2 = make_target()
    target2["virtualModels"]["agg:haiku"]["defaultPool"][0]["variant"] = "high"
    target2["virtualModels"]["agg:haiku"]["defaultPool"][0]["weight"] = 9
    target2["virtualModels"]["agg:sonnet"]["defaultPool"] = [
        m for m in target2["virtualModels"]["agg:sonnet"]["defaultPool"]
        if (m["port"], m["model"]) != m_sonnet.key
    ]
    if not target2["virtualModels"]["agg:sonnet"]["defaultPool"]:
        target2["virtualModels"]["agg:sonnet"]["defaultPool"] = [{"port": 8091, "model": "backup-m"}]
    eng.reload(target2)

    refreshed = eng.pick_member("agg:haiku", "sess-h")
    assert refreshed.variant == "high" and refreshed.weight == 9, (
        f"reload 后粘性成员应同步最新 variant/weight，实际 {refreshed}"
    )
    assert ("agg:sonnet", "sess-s") not in eng._sessions, "已从 defaultPool 移除的成员粘性应被删除"
    assert ("agg:sonnet", m_sonnet.port, m_sonnet.model) not in eng._stats, (
        "已移除成员的 _stats 应被裁剪"
    )
    assert ("agg:haiku", m_haiku.port, m_haiku.model) in eng._stats


async def test_per_vm_stats_isolation():
    """两虚拟模型共享同一 (port, model) 时，_stats 与 get_stats() 必须按 vm_id 完全隔离。"""
    target = make_target()
    target["virtualModels"] = {
        "agg:vm1": {"defaultPool": [{"port": 8082, "model": "shared-model"}], "fallbackPool": []},
        "agg:vm2": {"defaultPool": [{"port": 8082, "model": "shared-model"}], "fallbackPool": []},
    }
    eng = AggregatorEngine(target, rng=random.Random(1))

    async def ok_send(m, info):
        return fake_response(200, '{"ok":true}')

    async def err_send(m, info):
        return fake_response(401, '{"error":"auth"}')

    await eng.route_request("agg:vm1", None, ok_send)
    await eng.route_request("agg:vm1", None, ok_send)
    try:
        await eng.route_request("agg:vm2", None, err_send)
    except AllPoolsExhausted:
        pass

    stats = eng.get_stats()["virtual_models"]
    assert stats["agg:vm1"]["8082:shared-model"]["ok"] == 2
    assert stats["agg:vm1"]["8082:shared-model"]["err"] == 0
    assert stats["agg:vm2"]["8082:shared-model"]["ok"] == 0
    assert stats["agg:vm2"]["8082:shared-model"]["err"] == 1


def test_get_probe_info():
    """get_probe_info(port) 返回该端口首个配置模型（defaultPool 优先于 fallbackPool）与熔断 reason。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(1))
    eng.trip(8082, "402_billing")
    model_8082, reason_8082 = eng.get_probe_info(8082)
    assert model_8082 == "claude-sonnet-5", f"应返回 defaultPool 首个模型，实际 {model_8082}"
    assert reason_8082 == "402_billing"

    model_8094, reason_8094 = eng.get_probe_info(8094)
    assert model_8094 == "some-model", f"fallbackPool 端口应返回其模型，实际 {model_8094}"
    assert reason_8094 == ""

    model_unknown, reason_unknown = eng.get_probe_info(9999)
    assert model_unknown is None and reason_unknown == ""


async def test_quota_text_in_403_429_500_trips_port_breaker():
    """403/429/500 响应体含配额文本时，均应触发端口熔断（reason=quota_text）并立即换端点。"""
    for status in (403, 429, 500):
        eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
        tripped = spy_trip(eng)
        calls = []

        async def send_fn(member, info, _st=status):
            calls.append(member.port)
            if len(calls) == 1:
                return fake_response(_st, '{"error":{"message":"insufficient credit balance"}}')
            return fake_response(200, '{"ok":true}')

        member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
        assert len(calls) == 2, f"{status}+配额词应立即换端点不重打同端点，实际 {calls}"
        assert calls[0] != calls[1]
        assert getattr(result, "status_code", None) == 200
        assert tripped == [(calls[0], "quota_text")], f"{status}+配额词应熔断，实际 {tripped}"
        stats = eng.get_stats()["virtual_models"]["agg:pair"]
        failed_key = next(k for k in stats if k.startswith(f"{calls[0]}:"))
        assert stats[failed_key]["error_types"].get("quota_text") == 1


async def test_413_422_and_context_length_exceeded_pass_through_without_retrying():
    """413 / 422 / context_length_exceeded 应直接透传给客户端，不重试也不熔断。"""
    cases = [
        (413, '{"error":"payload too large"}', "413_payload_too_large"),
        (422, '{"error":"unprocessable entity"}', "422_validation"),
        (400, '{"error":{"message":"maximum context_length_exceeded for model"}}', "context_length_exceeded"),
    ]
    for status, body, expected_code in cases:
        eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
        tripped = spy_trip(eng)
        calls = []
        resp_obj = fake_response(status, body)

        async def send_fn(member, info, _r=resp_obj):
            calls.append(member.port)
            return _r

        member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
        assert len(calls) == 1, f"{expected_code} 不应重试，实际 {calls}"
        assert result is resp_obj
        assert tripped == []
        stats = eng.get_stats()["virtual_models"]["agg:pair"]
        key = next(k for k in stats if k.startswith(f"{member.port}:"))
        assert stats[key]["error_types"].get(expected_code) == 1


async def test_524_and_529_fail_over_immediately_without_tripping():
    """524 / 529 应立即换端点失败转移，不 sleep 同端点重试也不中止池/熔断。"""
    for status, expected_code in ((524, "524_origin_timeout"), (529, "529_overloaded")):
        sleeps = []

        async def fake_sleep(sec):
            sleeps.append(sec)

        eng = AggregatorEngine(two_member_target(), rng=random.Random(1), sleep_fn=fake_sleep)
        tripped = spy_trip(eng)
        calls = []

        async def send_fn(member, info, _st=status):
            calls.append(member.port)
            if len(calls) == 1:
                return fake_response(_st, '{"error":"upstream overloaded/timeout"}')
            return fake_response(200, '{"ok":true}')

        member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
        assert len(calls) == 2 and calls[0] != calls[1], f"{status} 应立即换端点，实际 {calls}"
        assert sleeps == [], f"{status} 不应同端点 sleep 重试"
        assert tripped == []
        assert getattr(result, "status_code", None) == 200
        stats = eng.get_stats()["virtual_models"]["agg:pair"]
        failed_key = next(k for k in stats if k.startswith(f"{calls[0]}:"))
        assert stats[failed_key]["error_types"].get(expected_code) == 1


async def test_status_code_none_non_string_classifies_as_502_failover():
    """status_code=None 的非字符串破损响应对象应按 502_bad_gateway 换端点，绝不能当 success 返回。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))
    tripped = spy_trip(eng)
    calls = []
    broken_obj = types.SimpleNamespace(status_code=None, headers={"content-type": "application/json"}, text="broken")

    async def send_fn(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return broken_obj
        return fake_response(200, '{"ok":true}')

    member, result = await eng.route_request("agg:pair", session_id=None, send_fn=send_fn)
    assert len(calls) == 2 and calls[0] != calls[1], f"非字符串 status_code=None 应换端点，实际 {calls}"
    assert getattr(result, "status_code", None) == 200
    assert tripped == []
    stats = eng.get_stats()["virtual_models"]["agg:pair"]
    failed_key = next(k for k in stats if k.startswith(f"{calls[0]}:"))
    assert stats[failed_key]["error_types"].get("502_bad_gateway") == 1


async def test_all_pools_exhausted_carries_last_decision_and_min_retry_after():
    """AllPoolsExhausted 应携带 last_decision、各次尝试最小 retry_after 与 uniform_status。"""
    target = two_member_target()
    target["virtualModels"]["agg:pair"]["defaultRetries"] = 2

    # 1. 全员 429 → uniform_status=True, retry_after 取最小值
    eng1 = AggregatorEngine(target, rng=random.Random(1))
    calls1 = []

    async def send_429(member, info):
        calls1.append(member.port)
        ra = "9" if len(calls1) == 1 else "2"
        return types.SimpleNamespace(
            status_code=429,
            headers={"content-type": "application/json", "Retry-After": ra},
            text='{"error":{"message":"rate limited"}}',
        )

    try:
        await eng1.route_request("agg:pair", session_id=None, send_fn=send_429)
        raise AssertionError("应抛 AllPoolsExhausted")
    except AllPoolsExhausted as e:
        assert e.last_decision is not None
        assert e.last_decision.http_status == 429
        assert e.last_decision.error_code == "429_rate_limit"
        assert e.retry_after == 2, f"应取最小 retry_after=2，实际 {e.retry_after}"
        assert e.uniform_status is True

    # 2. 混合失败（401 + 429）→ uniform_status=False, retry_after=4
    eng2 = AggregatorEngine(target, rng=random.Random(1))
    calls2 = []

    async def send_mixed(member, info):
        calls2.append(member.port)
        if len(calls2) == 1:
            return fake_response(401, '{"error":"bad token"}')
        return types.SimpleNamespace(
            status_code=429,
            headers={"content-type": "application/json", "Retry-After": "4"},
            text='{"error":"rate limited"}',
        )

    try:
        await eng2.route_request("agg:pair", session_id=None, send_fn=send_mixed)
        raise AssertionError("应抛 AllPoolsExhausted")
    except AllPoolsExhausted as e:
        assert e.last_decision is not None
        assert e.retry_after == 4
        assert e.uniform_status is False


def test_note_request_passes_latency_ms_with_fallback():
    """note_request 应把 latency_ms 作为关键字参数传给 _bump_aggregator_usage，并在旧签名时回退。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(1))
    member = eng.pick_member("agg:haiku", session_id=None)

    recorded_new = []
    stub_new = types.ModuleType("server")

    def bump_new(vm_id, port, model, outcome, error_type, *, latency_ms=None):
        recorded_new.append((vm_id, port, model, outcome, error_type, latency_ms))

    stub_new._bump_aggregator_usage = bump_new
    saved = sys.modules.get("server")
    sys.modules["server"] = stub_new
    try:
        eng.note_request(member, "ok", 42.5, vm_id="agg:haiku")
        assert recorded_new == [("agg:haiku", 8082, "claude-haiku-4.5", "ok", None, 42.5)]

        # 旧 5 参数签名抛 TypeError 时应回退成功
        recorded_old = []

        def bump_old(vm_id, port, model, outcome, error_type):
            recorded_old.append((vm_id, port, model, outcome, error_type))

        stub_new._bump_aggregator_usage = bump_old
        eng.note_request(member, "err", 13.0, error_type="401_auth", vm_id="agg:haiku")
        assert recorded_old == [("agg:haiku", 8082, "claude-haiku-4.5", "err", "401_auth")]
    finally:
        if saved is None:
            sys.modules.pop("server", None)
        else:
            sys.modules["server"] = saved


async def test_min_retry_after_ignores_non_rate_limit_statuses():
    """408(默认 retry_after=1) / 502(默认 2) 不应覆盖 429(Retry-After=60) 的 min_retry_after。"""
    target = two_member_target()
    target["virtualModels"]["agg:pair"]["defaultRetries"] = 2

    async def noop_sleep(_):
        return None

    eng = AggregatorEngine(target, rng=random.Random(1), sleep_fn=noop_sleep)
    calls = []

    async def send_429_then_408(member, info):
        calls.append(member.port)
        if len(calls) == 1:
            return types.SimpleNamespace(
                status_code=429,
                headers={"content-type": "application/json", "Retry-After": "60"},
                text='{"error":"rate limited"}',
            )
        return fake_response(408, '{"error":"timeout"}')

    try:
        await eng.route_request("agg:pair", session_id=None, send_fn=send_429_then_408)
        raise AssertionError("应抛 AllPoolsExhausted")
    except AllPoolsExhausted as e:
        assert e.retry_after == 60, f"408 不应把 min_retry_after 拉低到 1，实际 {e.retry_after}"


async def test_read_error_body_text_reads_sse_on_http_error_status_and_caps_max_bytes():
    """status_code >= 400 且为 text/event-stream 时应读取错误体并受 max_bytes 限制。"""
    eng = AggregatorEngine(two_member_target(), rng=random.Random(1))

    class SseResp:
        def __init__(self, status_code, payload: bytes, text_val: str):
            self.status_code = status_code
            self.headers = {"Content-Type": "text/event-stream; charset=utf-8"}
            self._payload = payload
            self.text = text_val
            self.aread_calls = 0

        async def aread(self):
            self.aread_calls += 1
            return self._payload

    sse_400 = SseResp(400, b"data: " + b"x" * 100, "data: " + "x" * 100)
    body_400 = await eng._read_error_body_text(sse_400, max_bytes=20)
    assert sse_400.aread_calls == 1
    assert body_400 == "data: " + "x" * 14, repr(body_400)
    assert eng._extract_body_text(sse_400).startswith("data: xxx")

    sse_200 = SseResp(200, b"data: ok\n\n", "data: ok\n\n")
    assert await eng._read_error_body_text(sse_200) == ""
    assert sse_200.aread_calls == 0
    assert eng._extract_body_text(sse_200) == ""


async def test_http_adapter_case_insensitive_session_headers():
    """http_adapter 应大小写不敏感提取 X-Session-Id / X-Conversation-Id 且不重复写入 x-session-id。"""
    import importlib

    captured_reqs = []

    class FakeHttpResp:
        status_code = 200
        reason_phrase = "OK"
        headers = {"content-type": "application/json"}

        async def aread(self):
            return b'{"ok":true}'

        async def aclose(self):
            pass

    class FakeClient:
        def build_request(self, method, url, headers=None, content=None):
            captured_reqs.append((method, url, headers, content))
            return (method, url, headers, content)

        async def send(self, req, stream=True):
            return FakeHttpResp()

    class FakeWriter:
        def __init__(self):
            self.buf = bytearray()
            self.closed = False

        def write(self, data):
            self.buf.extend(data)

        async def drain(self):
            pass

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    async def fake_get_http_client():
        return FakeClient()

    async def fake_write_response(writer, resp, stats=None, **_kw):
        return resp.status_code, None

    target = two_member_target()
    stub = types.ModuleType("server")
    stub.get_http_client = fake_get_http_client
    stub.logger = types.SimpleNamespace(
        info=lambda *a, **k: None,
        warning=lambda *a, **k: None,
        debug=lambda *a, **k: None,
        error=lambda *a, **k: None,
        exception=lambda *a, **k: None,
    )
    stub._PROXY_STRIP_RESP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length"}
    stub._TARGET_STATS = {}
    stub._AGGREGATOR_ENGINE = AggregatorEngine(target, rng=random.Random(1))
    stub._write_response = fake_write_response

    saved_srv = sys.modules.get("server")
    saved_adapter = sys.modules.pop("gateways.aggregator.http_adapter", None)
    sys.modules["server"] = stub
    try:
        adapter = importlib.import_module("gateways.aggregator.http_adapter")
        # 1) Mixed-case X-Session-Id is used for session stickiness AND not duplicated as x-session-id
        await adapter._handle_aggregate_request(
            None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"X-Session-Id": "sess-ci-1"}, b'{"model":"agg:pair","messages":[]}',
        )
        fwd1 = captured_reqs[-1][2]
        session_keys_1 = [k for k in fwd1 if k.lower() == "x-session-id"]
        assert session_keys_1 == ["X-Session-Id"], f"不应重复写 x-session-id，实际 {fwd1}"
        assert fwd1["X-Session-Id"] == "sess-ci-1"
        port1 = int(captured_reqs[-1][1].split(":")[2].split("/")[0])

        # Same mixed-case session hits sticky member
        await adapter._handle_aggregate_request(
            None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"x-session-id": "sess-ci-1"}, b'{"model":"agg:pair","messages":[]}',
        )
        port2 = int(captured_reqs[-1][1].split(":")[2].split("/")[0])
        assert port2 == port1, f"应命中粘性成员 {port1}，实际 {port2}"

        # 2) Mixed-case X-Conversation-Id falls back into forwarded x-session-id
        await adapter._handle_aggregate_request(
            None, FakeWriter(), target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"X-Conversation-Id": "conv-ci-2"}, b'{"model":"agg:pair","messages":[]}',
        )
        fwd3 = captured_reqs[-1][2]
        assert fwd3.get("x-session-id") == "conv-ci-2", fwd3
    finally:
        sys.modules.pop("gateways.aggregator.http_adapter", None)
        if saved_adapter is not None:
            sys.modules["gateways.aggregator.http_adapter"] = saved_adapter
        if saved_srv is None:
            sys.modules.pop("server", None)
        else:
            sys.modules["server"] = saved_srv


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for t in tests:
        try:
            if asyncio.iscoroutinefunction(t):
                asyncio.run(t())
            else:
                t()
            print(f"PASS {t.__name__}")
            globals()["passed"] += 1
        except AssertionError as e:
            print(f"FAIL {t.__name__}: {e}")
            globals()["failed"] += 1
        except Exception as e:
            print(f"ERROR {t.__name__}: {e}")
            globals()["failed"] += 1
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
