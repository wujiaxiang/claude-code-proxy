"""AggregatorEngine 端到端集成场景测试（脚本式，无 pytest，全注入 fake）。

覆盖 6 个验收场景：
1. happy path + 会话粘性
2. 熔断 + 降级（含 429 不触发熔断的回归）
3. 探测恢复
4. 空降级池边界
5. 热重载保状态
6. 多虚拟模型隔离

用法: python test_aggregator_e2e.py
"""
import asyncio
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from gateways.aggregator.engine import AggregatorEngine, AllPoolsExhausted  # noqa: E402

passed = 0
failed = 0


def make_target(**overrides):
    """与 test_aggregator.py 的 make_target 保持同构，供 route_request 集成场景使用。"""
    target = {
        "label": "aggregator", "listenPort": 8080, "category": "aggregate", "handler": "aggregator",
        "poolDefaults": {"defaultRetries": 3, "fallbackRetries": 1, "sessionAffinityTtlSeconds": 3600,
                          "probeIntervalSeconds": 300, "weight": 1},
        "quotaErrorPatterns": ["insufficient credit", "quota exceeded", "余额不足",
                               r"credits? exhausted", r"\b402\b"],
        "virtualModels": {
            "agg:sonnet": {
                "defaultPool": [
                    {"port": 8082, "model": "claude-sonnet-5", "weight": 3},
                    {"port": 8084, "model": "deepseek-v4-pro", "weight": 2},
                    {"port": 8090, "model": "openrouter/auto", "weight": 1},
                ],
                "fallbackPool": [{"port": 8094, "model": "some-model"}],
                "defaultRetries": 3, "fallbackRetries": 1,
            },
            "agg:opus": {
                "defaultPool": [{"port": 8092, "model": "gemini-opus-like"}],
                "fallbackPool": [],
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


# 429 / 限流类文本样例（来自 server.py _VENDOR_ERROR_PATTERNS 典型值），必须绝不触发熔断
RATE_LIMIT_TEXTS = [
    "429 rate_limit_exceeded: slow down",
    "too_many_requests, please retry later",
    "google.api_core.exceptions.ResourceExhausted: 429",
    "rate_limit_error: overloaded_error",
]

QUOTA_TEXT = "Error: insufficient credit balance, please top up"


# ─── 场景 1: happy path + 会话粘性 ───

async def test_e2e_happy_path_session_sticky():
    """同一会话标识连续两次请求 → 同一成员被转发；第二次命中会话缓存未重新选择。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(11))
    calls = []

    async def fake_send(member, info):
        calls.append((member.port, member.model, info["attempt"], info["pool"]))
        return "ok body"

    member1, result1 = await eng.route_request("agg:sonnet", session_id="sess-happy", send_fn=fake_send)
    assert result1 == "ok body"

    stats_before = eng.session_stats()
    member2, result2 = await eng.route_request("agg:sonnet", session_id="sess-happy", send_fn=fake_send)
    stats_after = eng.session_stats()

    assert member2.key == member1.key, f"会话粘性丢失: {member2.key} != {member1.key}"
    assert len(calls) == 2, f"应恰好两次 send_fn 调用（各一次成功），实际 {len(calls)}"
    assert calls[0][:2] == (member1.port, member1.model)
    assert calls[1][:2] == (member1.port, member1.model)
    # 第二次命中缓存：hits 增加，lookups 增加，且未产生第二个 tried port（说明未重新走加权选择的重试循环）
    assert stats_after["hits"] == stats_before["hits"] + 1
    assert stats_after["lookups"] == stats_before["lookups"] + 1


# ─── 场景 2: 熔断 + 降级 + 429 回归 ───

async def test_e2e_trip_and_fallback_degrade():
    """默认池成员返回配额不足文本 → trip 生效、跨虚拟模型排除；请求降级池成功。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(5))
    calls = []

    async def fake_send(member, info):
        calls.append((member.port, member.model, info["pool"]))
        if info["pool"] == "default":
            return QUOTA_TEXT
        return "fallback ok body"

    member, result = await eng.route_request("agg:sonnet", session_id=None, send_fn=fake_send)

    # (b) 降级池成功
    assert member.port == 8094 and member.model == "some-model"
    assert result == "fallback ok body"
    degraded_calls = [c for c in calls if c[2] == "fallback"]
    assert degraded_calls == [(8094, "some-model", "fallback")]

    # (a) 默认池里被打过的成员全部被 trip（因为 QUOTA_TEXT 对每次尝试都返回）
    default_calls = [c for c in calls if c[2] == "default"]
    tripped_now = eng.tripped_ports()
    for port, _, _ in default_calls:
        assert port in tripped_now and tripped_now[port].state == "tripped"

    # 熔断跨虚拟模型生效：若 agg:haiku 恰好也用到某个被熔断端口，应被排除
    tripped_port_set = set(tripped_now.keys())
    if 8082 in tripped_port_set:
        try:
            eng.pick_member("agg:haiku", session_id=None)
            raise AssertionError("agg:haiku 唯一成员端口若被熔断应抛错")
        except ValueError:
            pass

    stats = eng.get_stats()
    fb_stats = stats["virtual_models"]["agg:sonnet"]["8094:some-model"]
    assert fb_stats["degraded"] == 1


async def test_e2e_rate_limit_never_trips_regression():
    """关键回归：429/限流文本不匹配 quotaErrorPatterns，引擎不将其识别为配额错误，
    因此既不触发熔断，也不会像 quota_error 那样强制换成员重试——响应体内容本身
    对引擎不透明，只有显式抛异常或命中 quota_error 才会让 route_request 继续换成员。
    这里验证：命中限流文本的响应被当作该成员的一次"正常"应答直接返回，且全程无端口被 trip。"""
    for rate_limit_text in RATE_LIMIT_TEXTS:
        eng = AggregatorEngine(make_target(), rng=random.Random(9))
        calls = []

        async def fake_send(member, info, _text=rate_limit_text):
            calls.append((member.port, info["pool"]))
            return _text

        member, result = await eng.route_request("agg:sonnet", session_id=None, send_fn=fake_send)

        # 不应有任何端口被熔断（回归的核心断言）
        assert eng.tripped_ports() == {}, f"'{rate_limit_text}' 不应触发熔断，但触发了: {eng.tripped_ports()}"
        # 未命中 quota_error → 引擎在第一次尝试就把该响应当作成功结果返回，仅尝试 1 次
        default_attempts = [c for c in calls if c[1] == "default"]
        assert len(default_attempts) == 1, f"非 quota 文本不应触发换成员重试，实际尝试 {len(default_attempts)} 次"
        assert result == rate_limit_text
        assert member.port in (8082, 8084, 8090)

        stats = eng.get_stats()
        member_stats = stats["virtual_models"]["agg:sonnet"][f"{member.port}:{member.model}"]
        assert member_stats["ok"] == 1, "限流文本应被记为该成员的一次 ok（非 err/degraded），证明未被误判为配额错误"


# ─── 场景 3: 探测恢复 ───

def test_e2e_probe_recovery_cycle():
    """trip 后注入时钟前进超过 probeIntervalSeconds → probe_due_ports 返回该端口；
    record_probe_result(True) 恢复可再选；record_probe_result(False) 保持 tripped 不可选。"""
    clock = FakeClock(2000.0)
    eng = AggregatorEngine(make_target(), clock=clock, rng=random.Random(2))

    eng.trip(8082, "quota_error")
    assert eng.probe_due_ports() == [], "未到探测间隔不应返回该端口"

    clock.advance(301)
    due = eng.probe_due_ports()
    assert due == [8082]

    # False 分支：保持 tripped，不可选
    eng.record_probe_result(8082, False)
    assert eng.tripped_ports()[8082].state == "tripped"
    try:
        eng.pick_member("agg:haiku", session_id=None)
        raise AssertionError("端口仍应熔断不可选")
    except ValueError:
        pass

    clock.advance(301)
    due2 = eng.probe_due_ports()
    assert due2 == [8082]

    # True 分支：恢复 normal 可再选
    eng.record_probe_result(8082, True)
    assert 8082 not in eng.tripped_ports()
    m = eng.pick_member("agg:haiku", session_id=None)
    assert m.port == 8082


# ─── 场景 4: 空降级池边界 ───

async def test_e2e_empty_fallback_pool_raises():
    """agg:opus（无 fallbackPool 配置内容）默认池全失败 → route_request 抛 AllPoolsExhausted。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(1))

    async def fake_send(member, info):
        raise RuntimeError(f"upstream connection refused on port {member.port}")

    try:
        await eng.route_request("agg:opus", session_id=None, send_fn=fake_send)
        raise AssertionError("空降级池 + 默认池全失败应抛 AllPoolsExhausted")
    except AllPoolsExhausted as e:
        assert isinstance(e.last_error, RuntimeError)
        assert "upstream connection refused on port 8092" in str(e.last_error)


# ─── 场景 5: 热重载保状态 ───

async def test_e2e_reload_preserves_and_clears_state():
    """reload(相同配置) 两次 → 会话粘性和熔断状态都保留；配置变化移除端口 → 该端口熔断状态清除。"""
    eng = AggregatorEngine(make_target(), rng=random.Random(4))

    async def fake_send(member, info):
        return "ok"

    member, _ = await eng.route_request("agg:sonnet", session_id="reload-sess", send_fn=fake_send)
    eng.trip(8090, "quota_error")
    assert 8090 in eng.tripped_ports()

    eng.reload(make_target())
    eng.reload(make_target())
    assert 8090 in eng.tripped_ports(), "同配置 reload 两次后熔断状态应保留"
    assert ("agg:sonnet", "reload-sess") in eng._sessions, "会话粘性应保留"
    assert eng._sessions[("agg:sonnet", "reload-sess")].member.key == member.key

    target2 = make_target()
    target2["virtualModels"]["agg:sonnet"]["defaultPool"] = [
        {"port": 8082, "model": "claude-sonnet-5", "weight": 3},
        {"port": 8084, "model": "deepseek-v4-pro", "weight": 2},
    ]
    eng.reload(target2)
    assert 8090 not in eng.tripped_ports(), "移除引用端口后熔断状态应清除"


# ─── 场景 6: 多虚拟模型隔离 ───

async def test_e2e_multi_vm_isolation_shared_port():
    """agg:sonnet 与 agg:opus 共享 8082 端口，全面隔离性验证。"""
    target = make_target()
    target["virtualModels"]["agg:opus"] = {
        "defaultPool": [{"port": 8082, "model": "claude-opus-4.8"}],
        "fallbackPool": [],
    }
    eng = AggregatorEngine(target, rng=random.Random(6))
    calls = []

    async def fake_send(member, info):
        calls.append((member.port, member.model))
        return "ok"

    # (a) agg:sonnet 请求绝不选中 agg:opus 独有成员
    for i in range(30):
        m, _ = await eng.route_request("agg:sonnet", session_id=f"iso-{i}", send_fn=fake_send)
        assert m.model != "claude-opus-4.8"
    assert all(model != "claude-opus-4.8" for _port, model in calls)

    # (b) 同一会话标识在两虚拟模型下各建独立粘性，互不干扰
    m_sonnet, _ = await eng.route_request("agg:sonnet", session_id="shared-sess", send_fn=fake_send)
    m_opus, _ = await eng.route_request("agg:opus", session_id="shared-sess", send_fn=fake_send)
    assert m_opus.port == 8082 and m_opus.model == "claude-opus-4.8"
    m_sonnet_again, _ = await eng.route_request("agg:sonnet", session_id="shared-sess", send_fn=fake_send)
    m_opus_again, _ = await eng.route_request("agg:opus", session_id="shared-sess", send_fn=fake_send)
    assert m_sonnet_again.key == m_sonnet.key, "agg:sonnet 会话粘性应独立保持"
    assert m_opus_again.key == m_opus.key, "agg:opus 会话粘性应独立保持"

    # (c) trip(8082) → 两个虚拟模型都失去 8082；不引用 8082 的第三方虚拟模型完全不受影响
    target["virtualModels"]["agg:untouched"] = {
        "defaultPool": [{"port": 8093, "model": "unrelated-model"}],
        "fallbackPool": [],
    }
    eng.reload(target)
    eng.trip(8082, "quota_error")

    for i in range(20):
        m = eng.pick_member("agg:sonnet", session_id=None)
        assert m.port != 8082
    try:
        eng.pick_member("agg:opus", session_id=None)
        raise AssertionError("agg:opus 唯一成员在 8082，应抛错")
    except ValueError:
        pass
    m_unrelated = eng.pick_member("agg:untouched", session_id=None)
    assert m_unrelated.port == 8093, "未引用 8082 的虚拟模型不应受影响"

    # (d) 未知虚拟模型 → ValueError（server.py 层转 400，此处只验证引擎层契约）
    try:
        eng.pick_member("agg:不存在", session_id=None)
        raise AssertionError("未知虚拟模型应抛 ValueError")
    except ValueError:
        pass
    try:
        await eng.route_request("agg:不存在", session_id=None, send_fn=fake_send)
        raise AssertionError("未知虚拟模型 route_request 应抛 ValueError")
    except ValueError:
        pass


def test_e2e_member_variant_optional_thinking_level():
    """池成员可选 variant（思考等级）：配置给出则解析为该等级；
    未给出 / 空串 / 纯空白 → None（default，聚合时不强制，覆盖客户端自带值）。"""
    t = make_target()
    t["virtualModels"] = {
        "agg:var-set": {"defaultPool": [{"port": 8082, "model": "gpt-6-luna", "variant": "high"}]},
        "agg:var-missing": {"defaultPool": [{"port": 8082, "model": "gpt-6-luna"}]},
        "agg:var-empty": {"defaultPool": [{"port": 8082, "model": "gpt-6-luna", "variant": ""}]},
        "agg:var-blank": {"defaultPool": [{"port": 8082, "model": "gpt-6-luna", "variant": "   "}]},
    }
    eng = AggregatorEngine.from_target(t)

    assert eng.pick_member("agg:var-set", session_id=None).variant == "high", \
        "配置 variant=high 应解析到成员"
    assert eng.pick_member("agg:var-missing", session_id=None).variant is None, \
        "未配置 variant 应为 None（default）"
    assert eng.pick_member("agg:var-empty", session_id=None).variant is None, \
        "variant 空串应归一化为 None（default）"
    assert eng.pick_member("agg:var-blank", session_id=None).variant is None, \
        "variant 纯空白应归一化为 None（default）"


# ─── 场景 7: HTTP Adapter 探测恢复严格判定 & 非流式资源释放/状态统计 ───

import contextlib  # noqa: E402
import importlib  # noqa: E402
import types  # noqa: E402


@contextlib.contextmanager
def _stub_http_adapter(fake_client):
    """在无完整 server.py 依赖环境下导入并驱动 gateways.aggregator.http_adapter。"""
    logs = {"info": [], "warning": [], "error": []}
    target_stats = {}

    async def fake_get_http_client():
        return fake_client

    async def fake_write_error_response(writer, status, message):
        writer.errors.append((status, message))

    async def fake_write_response(writer, resp, stats=None, **_kw):
        writer.streamed.append(resp)
        if stats is not None and resp.status_code < 400:
            stats["passthroughOk"] += 1
        return resp.status_code, None

    stub = types.ModuleType("server")
    stub.get_http_client = fake_get_http_client
    stub.logger = types.SimpleNamespace(
        info=logs["info"].append,
        warning=logs["warning"].append,
        debug=lambda *a, **k: None,
        error=logs["error"].append,
        exception=logs["error"].append,
    )
    stub._PROXY_STRIP_RESP_HEADERS = {"connection", "keep-alive", "transfer-encoding", "content-length"}
    stub._TARGET_STATS = target_stats
    stub._AGGREGATOR_ENGINE = None
    stub._write_error_response = fake_write_error_response
    stub._write_response = fake_write_response

    saved_srv = sys.modules.get("server")
    saved_adapter = sys.modules.pop("gateways.aggregator.http_adapter", None)
    sys.modules["server"] = stub
    try:
        adapter = importlib.import_module("gateways.aggregator.http_adapter")
        yield adapter, stub, logs, target_stats
    finally:
        sys.modules.pop("gateways.aggregator.http_adapter", None)
        if saved_adapter is not None:
            sys.modules["gateways.aggregator.http_adapter"] = saved_adapter
        if saved_srv is None:
            sys.modules.pop("server", None)
        else:
            sys.modules["server"] = saved_srv


async def test_e2e_prober_402_billing_not_cleared_by_404_or_400():
    """402_billing / quota_text 熔断探测：404/400/402/5xx/含配额词均不能清除熔断，且发送真实配置模型与关闭响应。"""
    clock = FakeClock(5000.0)
    eng = AggregatorEngine(make_target(), clock=clock, rng=random.Random(1))

    posted = []
    next_responses = []

    class FakeProbeResp:
        def __init__(self, status_code, text=""):
            self.status_code = status_code
            self.text = text
            self.closed = False

        async def aclose(self):
            self.closed = True

    class FakeClient:
        async def post(self, url, json=None, headers=None, timeout=None):
            posted.append((url, json))
            return next_responses.pop(0)

    with _stub_http_adapter(FakeClient()) as (adapter, _stub, _logs, _stats):
        # 1. 402_billing 被 404/400/402/500/200+quota_text 探测 → 均保持 tripped
        for status_code, body in [
            (404, "not found"),
            (400, "bad request"),
            (402, "payment required"),
            (500, "server error"),
            (200, "insufficient credit"),
            (429, "quota exceeded"),
        ]:
            eng.trip(8082, "402_billing")
            clock.advance(301)
            assert eng.probe_due_ports() == [8082]
            resp = FakeProbeResp(status_code, body)
            next_responses.append(resp)
            await adapter._probe_port(eng, 8082)
            assert resp.closed is True, f"探测响应应始终 aclose() ({status_code})"
            assert 8082 in eng.tripped_ports(), (
                f"402_billing 不应被 {status_code} ({body!r}) 清除熔断"
            )
            assert posted[-1][1]["model"] == "claude-sonnet-5", (
                f"探测载荷应使用端口配置模型，实际 {posted[-1][1]}"
            )

        # 2. 402_billing 收到 429(非配额词) 或 200(正常) → 恢复
        for status_code, body in [(429, "rate_limit_exceeded"), (200, '{"ok":true}')]:
            eng.trip(8082, "402_billing")
            clock.advance(301)
            assert eng.probe_due_ports() == [8082]
            resp = FakeProbeResp(status_code, body)
            next_responses.append(resp)
            await adapter._probe_port(eng, 8082)
            assert resp.closed is True
            assert 8082 not in eng.tripped_ports(), (
                f"402_billing 遇到 {status_code} ({body!r}) 应恢复"
            )

        # 3. quota_text 同理不被 404 清除
        eng.trip(8082, "quota_text")
        clock.advance(301)
        assert eng.probe_due_ports() == [8082]
        resp_q = FakeProbeResp(404, "not found")
        next_responses.append(resp_q)
        await adapter._probe_port(eng, 8082)
        assert 8082 in eng.tripped_ports(), "quota_text 不应被 404 清除"

        # 4. 非欠费 reason 仍按 < 500 判定
        eng.trip(8082, "transient_other")
        clock.advance(301)
        assert eng.probe_due_ports() == [8082]
        resp_nb = FakeProbeResp(404, "not found")
        next_responses.append(resp_nb)
        await adapter._probe_port(eng, 8082)
        assert 8082 not in eng.tripped_ports(), "非欠费 reason 收到 404 应恢复"


async def test_e2e_http_adapter_non_stream_status_stats_and_close():
    """http_adapter 非流式响应：<400 记 passthroughOk，>=400 记 passthroughError，并始终关闭 resp 与 writer。"""
    next_resps = []

    class FakeHttpResp:
        def __init__(self, status_code, payload: bytes, reason="OK"):
            self.status_code = status_code
            self.reason_phrase = reason
            self.headers = {"content-type": "application/json"}
            self._payload = payload
            self.closed = False

        async def aread(self):
            return self._payload

        async def aclose(self):
            self.closed = True

    class FakeClient:
        def build_request(self, method, url, headers=None, content=None):
            return (method, url, headers, content)

        async def send(self, req, stream=True):
            return next_resps.pop(0)

    class FakeWriter:
        def __init__(self):
            self.buf = bytearray()
            self.closed = False
            self.errors = []
            self.streamed = []

        def write(self, data):
            self.buf.extend(data)

        async def drain(self):
            pass

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    target = make_target()
    target["virtualModels"] = {
        "agg:single": {"defaultPool": [{"port": 8082, "model": "m1"}], "fallbackPool": []}
    }

    with _stub_http_adapter(FakeClient()) as (adapter, stub, _logs, target_stats):
        stub._AGGREGATOR_ENGINE = AggregatorEngine(target, rng=random.Random(1))

        # 200 → passthroughOk += 1, closed
        r_ok = FakeHttpResp(200, b'{"ok":true}', "OK")
        next_resps.append(r_ok)
        w1 = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w1, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {}, b'{"model":"agg:single","messages":[]}',
        )
        assert r_ok.closed is True and w1.closed is True
        assert target_stats["aggregator"]["passthroughOk"] == 1
        assert target_stats["aggregator"]["passthroughError"] == 0

        # 404 passthrough → passthroughError += 1, closed
        r_404 = FakeHttpResp(404, b'{"error":"not found"}', "Not Found")
        next_resps.append(r_404)
        w2 = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w2, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {}, b'{"model":"agg:single","messages":[]}',
        )
        assert r_404.closed is True and w2.closed is True
        assert target_stats["aggregator"]["passthroughOk"] == 1
        assert target_stats["aggregator"]["passthroughError"] == 1


async def test_e2e_http_adapter_stream_error_stats():
    """http_adapter 流式透传（text/event-stream）：<400 记 passthroughOk，>=400 记 passthroughError 且不记 passthroughOk。"""
    next_resps = []

    class FakeHttpResp:
        def __init__(self, status_code, headers=None, reason="OK"):
            self.status_code = status_code
            self.reason_phrase = reason
            self.headers = headers or {"content-type": "text/event-stream"}

        async def aclose(self):
            pass

    class FakeClient:
        def build_request(self, method, url, headers=None, content=None):
            return (method, url, headers, content)

        async def send(self, req, stream=True):
            return next_resps.pop(0)

    class FakeWriter:
        def __init__(self):
            self.buf = bytearray()
            self.closed = False
            self.errors = []
            self.streamed = []

        def write(self, data):
            self.buf.extend(data)

        async def drain(self):
            pass

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    target = make_target()
    target["virtualModels"] = {
        "agg:single": {"defaultPool": [{"port": 8082, "model": "m1"}], "fallbackPool": []}
    }

    with _stub_http_adapter(FakeClient()) as (adapter, stub, _logs, target_stats):
        stub._AGGREGATOR_ENGINE = AggregatorEngine(target, rng=random.Random(1))

        # 流式 200 → passthroughOk += 1
        next_resps.append(FakeHttpResp(200))
        w1 = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w1, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {}, b'{"model":"agg:single","stream":true,"messages":[]}',
        )
        assert target_stats["aggregator"]["passthroughOk"] == 1
        assert target_stats["aggregator"]["passthroughError"] == 0

        # 流式 404 → passthroughError += 1，不增加 passthroughOk
        next_resps.append(FakeHttpResp(404, reason="Not Found"))
        w2 = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w2, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {}, b'{"model":"agg:single","stream":true,"messages":[]}',
        )
        assert target_stats["aggregator"]["passthroughOk"] == 1, target_stats["aggregator"]
        assert target_stats["aggregator"]["passthroughError"] == 1, target_stats["aggregator"]


def _parse_raw_http_response(raw: bytes):
    head_bytes, body_bytes = raw.split(b"\r\n\r\n", 1)
    lines = head_bytes.decode("utf-8").split("\r\n")
    status_line = lines[0]
    status_code = int(status_line.split(" ", 2)[1])
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return status_code, headers, body_bytes


async def test_e2e_http_adapter_request_id_and_openai_errors():
    """http_adapter 应传播/回显 X-Request-Id，并在 400/500/502/AllPoolsExhausted 返回 OpenAI 错误信封与 X-Proxy-* 头。"""
    sent_requests = []
    next_resps = []

    class FakeHttpResp:
        def __init__(self, status_code, payload: bytes, reason="OK", headers=None):
            self.status_code = status_code
            self.reason_phrase = reason
            self.headers = headers or {"content-type": "application/json"}
            self._payload = payload
            self.closed = False

        async def aread(self):
            return self._payload

        async def aclose(self):
            self.closed = True

    class FakeClient:
        def build_request(self, method, url, headers=None, content=None):
            return {"method": method, "url": url, "headers": headers or {}, "content": content}

        async def send(self, req, stream=True):
            sent_requests.append(req)
            item = next_resps.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    class FakeWriter:
        def __init__(self):
            self.buf = bytearray()
            self.closed = False
            self.errors = []
            self.streamed = []

        def write(self, data):
            self.buf.extend(data)

        async def drain(self):
            pass

        def is_closing(self):
            return self.closed

        def close(self):
            self.closed = True

    target = make_target()
    target["virtualModels"] = {
        "agg:pair": {
            "defaultPool": [
                {"port": 8082, "model": "m1"},
                {"port": 8084, "model": "m2"},
            ],
            "fallbackPool": [],
            "defaultRetries": 2,
        }
    }

    with _stub_http_adapter(FakeClient()) as (adapter, stub, logs, _stats):
        # 1. 引擎初始化失败 → 500 + OpenAI envelope + X-Request-Id + X-Proxy-Origin
        broken_target = make_target()
        broken_target["virtualModels"] = {"agg:bad": {"defaultPool": []}}
        w_500 = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w_500, broken_target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"x-request-id": "rid-init-500"}, b'{"model":"agg:bad"}',
        )
        st, hdrs, body = _parse_raw_http_response(bytes(w_500.buf))
        assert st == 500 and w_500.closed
        assert hdrs["x-request-id"] == "rid-init-500"
        assert hdrs["x-proxy-origin"] == "aggregator:8080"
        assert hdrs["x-proxy-error-class"] == "500_upstream"
        err_json = json.loads(body.decode("utf-8"))["error"]
        assert err_json["param"] is None and err_json["code"] == "500_upstream"

        # 正常引擎就绪
        stub._AGGREGATOR_ENGINE = AggregatorEngine(target, rng=random.Random(1))

        # 2. GET /v1/models → 200 + X-Request-Id
        w_models = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w_models, target, "GET", "/v1/models", "/v1/models",
            {"x-request-id": "rid-models"}, b"",
        )
        st, hdrs, _ = _parse_raw_http_response(bytes(w_models.buf))
        assert st == 200 and hdrs["x-request-id"] == "rid-models"

        # 3. 未知模型 → 400 + x-correlation-id 映射为 X-Request-Id + OpenAI envelope + ERR 日志
        w_400 = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w_400, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"x-correlation-id": "corr-400"}, b'{"model":"agg:missing"}',
        )
        st, hdrs, body = _parse_raw_http_response(bytes(w_400.buf))
        assert st == 400 and w_400.closed
        assert hdrs["x-request-id"] == "corr-400"
        assert hdrs["x-proxy-origin"] == "aggregator:8080"
        assert hdrs["x-proxy-error-class"] == "400_client_error"
        err_json = json.loads(body.decode("utf-8"))["error"]
        assert err_json["type"] == "invalid_request_error"
        assert err_json["code"] == "400_client_error"
        assert err_json["param"] is None
        assert any("ERR rid=corr-400 hop=aggregator:8080 vm=agg:missing out=400 cls=400_client_error" in m for m in logs["warning"])

        # 4. 非流式 200 未传 request-id → 自动生成 req_... 并向下游转发 + 回显
        next_resps.append(FakeHttpResp(200, b'{"ok":true}', "OK"))
        w_ok = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w_ok, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {}, b'{"model":"agg:pair","messages":[]}',
        )
        st, hdrs, _ = _parse_raw_http_response(bytes(w_ok.buf))
        assert st == 200
        gen_rid = hdrs["x-request-id"]
        assert gen_rid.startswith("req_") and len(gen_rid) == 16
        assert sent_requests[-1]["headers"]["x-request-id"] == gen_rid

        # 5. 流式 200 → _write_response 收到的 resp.headers 含 X-Request-Id
        next_resps.append(FakeHttpResp(200, b"", "OK", headers={"content-type": "text/event-stream"}))
        w_stream = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w_stream, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"x-request-id": "rid-stream"}, b'{"model":"agg:pair","stream":true}',
        )
        assert len(w_stream.streamed) == 1
        assert w_stream.streamed[0].headers["X-Request-Id"] == "rid-stream"

        # 6. AllPoolsExhausted 全员 429 → 返回 429 + 最小 Retry-After + OpenAI envelope
        next_resps.append(FakeHttpResp(429, b'{"error":{"message":"slow down Bearer sk-topsecret123"}}', "Too Many Requests",
                                       headers={"content-type": "application/json", "Retry-After": "9"}))
        next_resps.append(FakeHttpResp(429, b'{"error":{"message":"still limited"}}', "Too Many Requests",
                                       headers={"content-type": "application/json", "Retry-After": "3"}))
        w_429 = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w_429, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"x-request-id": "rid-429"}, b'{"model":"agg:pair","messages":[]}',
        )
        st, hdrs, body = _parse_raw_http_response(bytes(w_429.buf))
        assert st == 429 and w_429.closed
        assert hdrs["x-request-id"] == "rid-429"
        assert hdrs["x-proxy-origin"] == "aggregator:8080"
        assert hdrs["x-proxy-error-class"] == "429_rate_limit"
        assert hdrs["retry-after"] == "3"
        err_json = json.loads(body.decode("utf-8"))["error"]
        assert err_json["type"] == "rate_limit_error" and err_json["code"] == "429_rate_limit"
        assert err_json["param"] is None and "agg:pair" in err_json["message"]
        assert "sk-topsecret123" not in body.decode("utf-8")

        # 7. AllPoolsExhausted 混合 401 + 429 → 回退 503 + all_pools_exhausted + Retry-After
        next_resps.append(FakeHttpResp(401, b'{"error":"bad key"}', "Unauthorized"))
        next_resps.append(FakeHttpResp(429, b'{"error":"limited"}', "Too Many Requests",
                                       headers={"content-type": "application/json", "Retry-After": "5"}))
        w_mix = FakeWriter()
        await adapter._handle_aggregate_request(
            None, w_mix, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
            {"x-request-id": "rid-mix"}, b'{"model":"agg:pair","messages":[]}',
        )
        st, hdrs, body = _parse_raw_http_response(bytes(w_mix.buf))
        assert st == 503
        assert hdrs["x-request-id"] == "rid-mix"
        assert hdrs["x-proxy-origin"] == "aggregator:8080"
        assert hdrs["x-proxy-error-class"] == "all_pools_exhausted"
        assert hdrs["retry-after"] == "5"
        assert json.loads(body.decode("utf-8"))["error"]["code"] == "all_pools_exhausted"

        # 8. 未预期异常 → 502 + OpenAI envelope + 脱敏
        async def boom_route(*_a, **_kw):
            raise RuntimeError("boom Bearer secret_tok_999 sk-abc12345")

        orig_route = stub._AGGREGATOR_ENGINE.route_request
        stub._AGGREGATOR_ENGINE.route_request = boom_route
        try:
            w_502 = FakeWriter()
            await adapter._handle_aggregate_request(
                None, w_502, target, "POST", "/v1/chat/completions", "/v1/chat/completions",
                {"x-request-id": "rid-502"}, b'{"model":"agg:pair","messages":[]}',
            )
            st, hdrs, body = _parse_raw_http_response(bytes(w_502.buf))
            assert st == 502 and w_502.closed
            assert hdrs["x-request-id"] == "rid-502"
            assert hdrs["x-proxy-origin"] == "aggregator:8080"
            assert hdrs["x-proxy-error-class"] == "502_bad_gateway"
            err_json = json.loads(body.decode("utf-8"))["error"]
            assert err_json["code"] == "502_bad_gateway" and err_json["param"] is None
            assert "secret_tok_999" not in body.decode("utf-8")
            assert "sk-abc12345" not in body.decode("utf-8")
        finally:
            stub._AGGREGATOR_ENGINE.route_request = orig_route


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
