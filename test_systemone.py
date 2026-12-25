"""System One 决策聚合端口单元测试（脚本式，无 pytest）。

用法: .venv/bin/python test_systemone.py
覆盖：路径/协议解析、模型清单、model→本地端口的转发拼装、未知模型/协议的错误路径、
targets.json decisionRoutes 校验。全部离线（stub httpx + stub server 模块）。
"""
import asyncio
import json
import sys
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import config_store  # noqa: E402
import gateways.systemone as so  # noqa: E402

passed = 0
failed = 0
failures = []


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"PASS {name}")
    else:
        failed += 1
        failures.append((name, detail))
        print(f"FAIL {name} {detail}")


# ══════════════════════════════════════════════════════════════════════════════
# stubs
# ══════════════════════════════════════════════════════════════════════════════
class FakeWriter:
    def __init__(self):
        self.buf = b""
        self.closed = False

    def write(self, b):
        self.buf += b

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class FakeResp:
    def __init__(self, status=200, body=b'{"answers":{}}', content_type="application/json"):
        self.status_code = status
        self.reason_phrase = "OK" if status < 400 else "Error"
        self.headers = {"content-type": content_type}
        self.url = types.SimpleNamespace(host="127.0.0.1")
        self._body = body

    async def aread(self):
        return self._body

    async def aiter_bytes(self):
        yield self._body

    async def aclose(self):
        pass


class FakeClient:
    """记录 build_request/send 的上游 URL 与 headers，返回预设响应。"""
    last = None
    resp = FakeResp()

    def __init__(self, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def build_request(self, method, url, headers=None, content=None):
        FakeClient.last = {"method": method, "url": url, "headers": dict(headers or {}), "content": content}
        return FakeClient.last

    async def send(self, req, stream=True):
        return FakeClient.resp


def make_server_stub():
    errs = []
    writes = []

    async def _write_error_response(writer, status, message, **_kw):
        errs.append((status, message))
        writer.write(f"ERR {status} {message}".encode())
        writer.close()

    async def _write_response(writer, resp, stats=None, write_state=None, _label=""):
        body = await resp.aread()
        writer.write(b"HTTP/1.1 %d %s\r\n" % (resp.status_code, resp.reason_phrase.encode()))
        writer.write(body)
        writer.close()
        if stats and resp.status_code < 400:
            stats["passthroughOk"] += 1
        return resp.status_code, body

    stub = types.ModuleType("server")
    stub.logger = types.SimpleNamespace(info=lambda *a, **k: None,
                                        warning=lambda *a, **k: None,
                                        exception=lambda *a, **k: None)
    stub._TARGET_HTTPX_TIMEOUT = 5.0
    stub._bump_model_stats = lambda label, model, outcome: writes.append((label, model, outcome))
    stub._write_error_response = _write_error_response
    stub._write_response = _write_response
    return stub, errs, writes


TARGET = {
    "label": "decisions",
    "listenPort": 8099,
    "handler": "systemone",
    "category": "aggregate",
    "decisionRoutes": {
        "microsoft-decision-1-1": {"port": 8082, "systemone": "/v1/systemone"},
        "gpt-6-luna-decisions": {"port": 8082, "decisions": "/v1/decisions"},
        "jev-1.14": {"port": 8094, "systemone": "/v1/systemone"},
    },
}


def run_handler(path, method="POST", body=None):
    stub, errs, writes = make_server_stub()
    sys.modules["server"] = stub
    orig_client = so.httpx.AsyncClient
    so.httpx.AsyncClient = FakeClient
    try:
        writer = FakeWriter()
        stats = {"totalRequests": 1, "passthroughOk": 0, "passthroughError": 0}
        payload = json.dumps(body).encode() if body is not None else b""
        asyncio.run(so._handle_systemone_request(
            writer, TARGET, method, path, path,
            {"content-type": "application/json", "authorization": "Bearer client-key",
             "host": "127.0.0.1:8099", "user-agent": "t"},
            payload, stats, "decisions",
        ))
        return writer, errs, writes, stats
    finally:
        so.httpx.AsyncClient = orig_client


# ══════════════════════════════════════════════════════════════════════════════
# 纯函数
# ══════════════════════════════════════════════════════════════════════════════
def test_clean_path():
    check("clean_path_query", so._clean_path("/v1/systemone?x=1", None) == "/v1/systemone")
    check("clean_path_slash", so._clean_path("/v1/systemone/", None) == "/v1/systemone")
    check("clean_path_fallback", so._clean_path(None, "/v1/models") == "/v1/models")


def test_protocol_for_path():
    check("proto_systemone", so._protocol_for_path("/v1/systemone") == "systemone")
    check("proto_systemone_bare", so._protocol_for_path("/systemone") == "systemone")
    check("proto_decisions", so._protocol_for_path("/v1/decisions") == "decisions")
    check("proto_unknown", so._protocol_for_path("/v1/chat/completions") is None)


def test_models_payload():
    p = so._models_payload(TARGET["decisionRoutes"])
    data = {m["id"]: m for m in p["data"]}
    check("models_object", p["object"] == "list")
    check("models_type_decision", all(m["type"] == "decision" for m in data.values()))
    check("models_protocols", data["gpt-6-luna-decisions"]["protocols"] == ["decisions"])
    check("models_protocols_multi", data["jev-1.14"]["protocols"] == ["systemone"])
    check("models_owned_by_port", data["microsoft-decision-1-1"]["owned_by"] == "port-8082")
    check("models_count", len(p["data"]) == 3)


# ══════════════════════════════════════════════════════════════════════════════
# handler 行为
# ══════════════════════════════════════════════════════════════════════════════
def test_get_models():
    writer, errs, writes, _ = run_handler("/v1/models", method="GET")
    text = writer.buf.decode()
    check("get_models_status", text.startswith("HTTP/1.1 200 OK"), text[:40])
    check("get_models_body", "microsoft-decision-1-1" in text and '"type": "decision"' in text)


def test_route_systemone():
    FakeClient.resp = FakeResp(200, b'{"answers":{"u":{"type":"noul","noul":0.5}}}')
    writer, errs, writes, stats = run_handler(
        "/v1/systemone",
        body={"model": "microsoft-decision-1-1", "state": "x",
              "questions": {"u": {"type": "noul", "instructions": "y"}}},
    )
    req = FakeClient.last
    check("route_url", req["url"] == "http://127.0.0.1:8082/v1/systemone", str(req["url"]))
    check("route_method", req["method"] == "POST")
    check("route_body_passthrough", json.loads(req["content"])["model"] == "microsoft-decision-1-1")
    check("route_strip_client_auth", "authorization" not in {k.lower() for k in req["headers"]})
    check("route_downstream_host", req["headers"].get("host") == "127.0.0.1:8082")
    check("route_client_got_200", writer.buf.startswith(b"HTTP/1.1 200"))
    check("route_stats_ok", stats["passthroughOk"] == 1)
    check("route_model_stat_ok", writes and writes[-1][2] == "ok")
    check("route_no_err", errs == [])


def test_route_decisions_protocol():
    FakeClient.resp = FakeResp(200, b"{}")
    writer, errs, writes, _ = run_handler(
        "/v1/decisions",
        body={"model": "gpt-6-luna-decisions", "state": "x"},
    )
    check("decisions_url", FakeClient.last["url"] == "http://127.0.0.1:8082/v1/decisions",
          str(FakeClient.last["url"]))


def test_wrong_protocol_for_model():
    writer, errs, writes, _ = run_handler(
        "/v1/decisions",
        body={"model": "microsoft-decision-1-1"},
    )
    check("wrong_proto_400", errs and errs[-1][0] == 400, str(errs))
    check("wrong_proto_hint", errs and "不支持" in errs[-1][1])


def test_unknown_model():
    writer, errs, writes, _ = run_handler("/v1/systemone", body={"model": "nope"})
    check("unknown_model_400", errs and errs[-1][0] == 400, str(errs))
    check("unknown_model_lists", errs and "microsoft-decision-1-1" in errs[-1][1])


def test_bad_path_and_method():
    _, errs, _, _ = run_handler("/v1/chat/completions", body={"model": "x"})
    check("bad_path_404", errs and errs[-1][0] == 404, str(errs))
    _, errs, _, _ = run_handler("/v1/systemone", method="GET")
    check("wrong_method_405", errs and errs[-1][0] == 405, str(errs))


def test_bad_json():
    stub, errs, writes = make_server_stub()
    sys.modules["server"] = stub
    writer = FakeWriter()
    asyncio.run(so._handle_systemone_request(
        writer, TARGET, "POST", "/v1/systemone", "/v1/systemone", {}, b"{not json", {}, "decisions"))
    check("bad_json_400", errs and errs[-1][0] == 400, str(errs))


def test_upstream_error_relayed():
    FakeClient.resp = FakeResp(403, b'{"error":{"type":"permission_error"}}')
    writer, errs, writes, _ = run_handler("/v1/systemone", body={"model": "jev-1.14"})
    text = writer.buf.decode(errors="replace")
    check("upstream_403_relayed", text.startswith("HTTP/1.1 403"), text[:40])
    check("upstream_err_model_stat", writes and writes[-1][2] == "err")


def test_upstream_error_stats():
    for status in (400, 500):
        FakeClient.resp = FakeResp(status, b'{"error":"bad"}')
        _, errs, writes, stats = run_handler("/v1/systemone", body={"model": "jev-1.14"})
        check(f"upstream_{status}_stats_err", stats["passthroughError"] == 1, str(stats))
        check(f"upstream_{status}_stats_no_ok", stats["passthroughOk"] == 0, str(stats))
        check(f"upstream_{status}_model_err", writes and writes[-1][2] == "err", str(writes))
        check(f"upstream_{status}_no_local_err", errs == [], str(errs))

    class TimeoutClient(FakeClient):
        async def send(self, req, stream=True):
            raise so.httpx.TimeoutException("timeout")

    class BoomClient(FakeClient):
        async def send(self, req, stream=True):
            raise RuntimeError("boom")

    for name, cls, expected_status in (
        ("timeout", TimeoutClient, 504),
        ("exception", BoomClient, 502),
    ):
        stub, errs, writes = make_server_stub()
        sys.modules["server"] = stub
        orig_client = so.httpx.AsyncClient
        so.httpx.AsyncClient = cls
        try:
            stats = {"totalRequests": 1, "passthroughOk": 0, "passthroughError": 0}
            asyncio.run(so._handle_systemone_request(
                FakeWriter(), TARGET, "POST", "/v1/systemone", "/v1/systemone",
                {"content-type": "application/json"},
                json.dumps({"model": "jev-1.14"}).encode(), stats, "decisions",
            ))
            check(f"upstream_{name}_stats_err", stats["passthroughError"] == 1, str(stats))
            check(f"upstream_{name}_stats_no_ok", stats["passthroughOk"] == 0, str(stats))
            check(f"upstream_{name}_model_err", writes and writes[-1][2] == "err", str(writes))
            check(f"upstream_{name}_http_{expected_status}", errs and errs[-1][0] == expected_status, str(errs))
        finally:
            so.httpx.AsyncClient = orig_client


def test_midstream_exception_after_headers_sent():
    """headers_sent=True 后发生异常：只关闭 writer，不得再写第二个 HTTP 错误响应。"""
    stub, errs, writes = make_server_stub()

    async def boom_after_headers(writer, resp, stats=None, write_state=None, _label=""):
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n")
        if write_state is not None:
            write_state["headers_sent"] = True
        raise RuntimeError("mid-stream failure")

    stub._write_response = boom_after_headers
    sys.modules["server"] = stub
    orig_client = so.httpx.AsyncClient
    so.httpx.AsyncClient = FakeClient
    try:
        writer = FakeWriter()
        stats = {"totalRequests": 1, "passthroughOk": 0, "passthroughError": 0}
        asyncio.run(so._handle_systemone_request(
            writer, TARGET, "POST", "/v1/systemone", "/v1/systemone",
            {"content-type": "application/json"},
            json.dumps({"model": "jev-1.14"}).encode(), stats, "decisions",
        ))
        check("midstream_writer_closed", writer.closed is True)
        check("midstream_no_second_error_write", errs == [], str(errs))
        check("midstream_single_http_header", writer.buf.count(b"HTTP/1.1") == 1 and b"ERR " not in writer.buf, repr(writer.buf))
        check("midstream_stats_err", stats["passthroughError"] == 1 and writes and writes[-1][2] == "err", str((stats, writes)))
    finally:
        so.httpx.AsyncClient = orig_client


# ══════════════════════════════════════════════════════════════════════════════
# targets.json 校验
# ══════════════════════════════════════════════════════════════════════════════
def _issues(route_target, extra=None):
    cfg = {"targets": [route_target]}
    if extra:
        cfg["targets"].append(extra)
    errs = config_store.validate_targets(cfg)
    return [e["msg"] for e in errs]


def test_validate_systemone_ok():
    msgs = _issues(TARGET)
    check("validate_ok", msgs == [], str(msgs))


def test_validate_systemone_missing_routes():
    t = {k: v for k, v in TARGET.items() if k != "decisionRoutes"}
    msgs = _issues(t)
    check("validate_missing_routes", any("decisionRoutes" in m for m in msgs), str(msgs))


def test_validate_systemone_bad_port():
    t = json.loads(json.dumps(TARGET))
    t["decisionRoutes"]["jev-1.14"] = {"port": 8099, "systemone": "/v1/systemone"}
    msgs = _issues(t)
    check("validate_self_port", any("不能路由到自身端口" in m for m in msgs), str(msgs))
    t["decisionRoutes"]["jev-1.14"] = {"port": "8082", "systemone": "/v1/systemone"}
    msgs = _issues(t)
    check("validate_port_type", any("port" in m for m in msgs), str(msgs))


def test_validate_systemone_no_protocol():
    t = json.loads(json.dumps(TARGET))
    t["decisionRoutes"]["jev-1.14"] = {"port": 8094}
    msgs = _issues(t)
    check("validate_no_protocol", any("systemone 或 decisions" in m for m in msgs), str(msgs))
    t["decisionRoutes"]["jev-1.14"] = {"port": 8094, "systemone": "v1/systemone"}
    msgs = _issues(t)
    check("validate_path_prefix", any("必须以 / 开头" in m for m in msgs), str(msgs))


def test_validate_target_host_exempt():
    t = dict(TARGET)
    t["targetHost"] = ""
    msgs = _issues(t)
    check("validate_targetHost_exempt", not any("targetHost" in m for m in msgs), str(msgs))


def test_real_config_has_8099():
    cfg = config_store.load_targets()
    errs = config_store.validate_targets(cfg)
    check("real_config_loads", not errs, str(errs[:3]))
    t = next((x for x in cfg.get("targets", []) if x.get("listenPort") == 8099), None)
    check("real_config_8099", t is not None and t.get("handler") == "systemone", str(t and t.get("handler")))
    check("real_config_8099_routes", bool((t or {}).get("decisionRoutes")))


def main():
    for fn in [
        test_clean_path, test_protocol_for_path, test_models_payload,
        test_get_models, test_route_systemone, test_route_decisions_protocol,
        test_wrong_protocol_for_model, test_unknown_model, test_bad_path_and_method,
        test_bad_json, test_upstream_error_relayed, test_upstream_error_stats,
        test_midstream_exception_after_headers_sent,
        test_validate_systemone_ok, test_validate_systemone_missing_routes,
        test_validate_systemone_bad_port, test_validate_systemone_no_protocol,
        test_validate_target_host_exempt, test_real_config_has_8099,
    ]:
        try:
            fn()
        except Exception as e:
            failed_inc(fn.__name__, repr(e))

    print(f"\n{passed}/{passed + failed} passed")
    if failures:
        for name, detail in failures:
            print(f"  FAILED {name}: {detail}")
        return 1
    return 0


def failed_inc(name, detail):
    global failed
    failed += 1
    failures.append((name, detail))
    print(f"FAIL {name} EXC {detail}")


if __name__ == "__main__":
    sys.exit(main())
