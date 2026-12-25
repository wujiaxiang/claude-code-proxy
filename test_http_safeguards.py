import asyncio
import json
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from server_http import (
    _parse_http_request,
    _MAX_REQUEST_BODY_BYTES,
    _get_or_create_request_id,
    _get_status_reason,
    _write_error_response,
    _write_response,
)
from anthropic_stream_convert import OpenAIStreamToAnthropicConverter, convert_openai_sse_to_anthropic

class MockReader:
    def __init__(self, data: bytes):
        self.data = data
        self.pos = 0

    async def readline(self):
        if self.pos >= len(self.data):
            return b""
        idx = self.data.find(b"\n", self.pos)
        if idx == -1:
            line = self.data[self.pos:]
            self.pos = len(self.data)
        else:
            line = self.data[self.pos:idx+1]
            self.pos = idx + 1
        return line

    async def read(self, n=-1):
        if self.pos >= len(self.data):
            return b""
        if n == -1:
            chunk = self.data[self.pos:]
            self.pos = len(self.data)
        else:
            chunk = self.data[self.pos:self.pos+n]
            self.pos += len(chunk)
        return chunk

class TestHttpSafeguards(unittest.TestCase):
    def test_malformed_content_length(self):
        raw = b"POST /v1/messages HTTP/1.1\r\nContent-Length: abc\r\n\r\nhello"
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertIsNone(method)
        self.assertIsNone(body)

    def test_negative_content_length(self):
        raw = b"POST /v1/messages HTTP/1.1\r\nContent-Length: -5\r\n\r\nhello"
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertIsNone(method)
        self.assertIsNone(body)

    def test_oversized_content_length(self):
        sz = _MAX_REQUEST_BODY_BYTES + 1
        raw = f"POST /v1/messages HTTP/1.1\r\nContent-Length: {sz}\r\n\r\n".encode()
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertIsNone(method)
        self.assertIsNone(body)

    def test_oversized_chunk_header_pre_read(self):
        # 4000001 hex is 67,108,865 bytes (greater than _MAX_REQUEST_BODY_BYTES = 67,108,864)
        # With NO payload bytes following! This proves it rejects immediately from header alone.
        raw = b"POST /v1/messages HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n4000001\r\n"
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertIsNone(method)
        self.assertIsNone(body)

    def test_oversized_chunked_body(self):
        sz = _MAX_REQUEST_BODY_BYTES + 100
        chunk_hex = hex(sz)[2:]
        raw = f"POST /v1/messages HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n{chunk_hex}\r\n".encode() + b"a" * sz + b"\r\n0\r\n\r\n"
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertIsNone(method)
        self.assertIsNone(body)

    def test_valid_content_length(self):
        raw = b"POST /v1/messages HTTP/1.1\r\nContent-Length: 5\r\n\r\nhello"
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertEqual(method, "POST")
        self.assertEqual(body, b"hello")

    def test_valid_chunked(self):
        raw = b"POST /v1/messages HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n"
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertEqual(method, "POST")
        self.assertEqual(body, b"hello")

    def test_eof_mid_chunked_body(self):
        # Immediate EOF after headers, no chunk size or 0\r\n\r\n
        raw = b"POST /v1/messages HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n"
        reader = MockReader(raw)
        async def run_test():
            return await asyncio.wait_for(_parse_http_request(reader), timeout=1.0)
        method, path, raw_path, headers, body = asyncio.run(run_test())
        self.assertIsNone(method)
        self.assertIsNone(body)

    def test_negative_chunk_size(self):
        raw = b"POST /v1/messages HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n-1\r\n"
        reader = MockReader(raw)
        method, path, raw_path, headers, body = asyncio.run(_parse_http_request(reader))
        self.assertIsNone(method)
        self.assertIsNone(body)

    def test_incremental_converter_emits_early(self):
        converter = OpenAIStreamToAnthropicConverter("claude-3-5-sonnet")
        start_frames = converter.start()
        self.assertTrue(len(start_frames) > 0)
        
        chunk_line = '{"choices":[{"delta":{"content":"Hello"},"index":0}]}'
        feed_frames = converter.feed_data_line(chunk_line)
        self.assertTrue(len(feed_frames) > 0, "Incremental converter should emit frames before finish() is called!")
        
        finish_frames = converter.finish()
        self.assertTrue(len(finish_frames) > 0)

    def test_get_or_create_request_id(self):
        self.assertEqual(_get_or_create_request_id({"X-Request-Id": "abc-123"}), "abc-123")
        self.assertEqual(_get_or_create_request_id({"x-correlation-id": "corr-1"}), "corr-1")
        self.assertEqual(
            _get_or_create_request_id({"x-correlation-id": "corr-1", "X-Request-Id": "req-1"}),
            "req-1",
        )
        gen = _get_or_create_request_id({})
        self.assertTrue(gen.startswith("req_") and len(gen) == 16, gen)

    def test_status_reason_524_and_529(self):
        self.assertEqual(_get_status_reason(524), "Origin Timeout")
        self.assertEqual(_get_status_reason(529), "Overloaded")

    def test_write_error_response_envelopes_and_headers(self):
        import server as _srv  # noqa: F401
        class _FakeWriter:
            def __init__(self):
                self.buf = bytearray()
                self.closed = False
            def write(self, data):
                self.buf.extend(data)
            async def drain(self):
                pass
            def close(self):
                self.closed = True

        w1 = _FakeWriter()
        asyncio.run(_write_error_response(
            w1, 504, "origin timed out",
            retry_after=5, error_type="timeout_error", error_code="524_origin_timeout",
            protocol="openai", request_id="req_1", origin="openrouter:8090", original_status=524,
        ))
        hdr1, body1 = bytes(w1.buf).split(b"\r\n\r\n", 1)
        self.assertIn(b"HTTP/1.1 504 Gateway Timeout", hdr1)
        self.assertIn(b"X-Request-Id: req_1", hdr1)
        self.assertIn(b"X-Proxy-Origin: openrouter:8090", hdr1)
        self.assertIn(b"X-Proxy-Original-Status: 524", hdr1)
        self.assertIn(b"X-Proxy-Error-Class: 524_origin_timeout", hdr1)
        self.assertIn(b"Retry-After: 5", hdr1)
        self.assertEqual(json.loads(body1), {
            "error": {"message": "origin timed out", "type": "timeout_error", "code": "524_origin_timeout", "param": None}
        })

        w2 = _FakeWriter()
        asyncio.run(_write_error_response(
            w2, 529, "overloaded",
            error_type="overloaded_error", error_code="529_overloaded",
            protocol="anthropic", request_id="req_2", origin="anthropic:8081", original_status=529,
        ))
        hdr2, body2 = bytes(w2.buf).split(b"\r\n\r\n", 1)
        self.assertIn(b"HTTP/1.1 529 Overloaded", hdr2)
        self.assertNotIn(b"X-Proxy-Original-Status", hdr2)
        self.assertNotIn(b"Retry-After", hdr2)
        self.assertEqual(json.loads(body2), {
            "type": "error", "error": {"type": "overloaded_error", "message": "overloaded"}
        })

    def test_write_response_extra_headers_no_duplicate_keys(self):
        import httpx
        class _FakeWriter:
            def __init__(self):
                self.buf = bytearray()
            def write(self, data):
                self.buf.extend(data)
            async def drain(self):
                pass
            def close(self):
                pass

        resp = httpx.Response(
            200,
            headers={"Content-Type": "application/json", "x-request-id": "upstream-old"},
            content=b'{"ok":true}',
        )
        w = _FakeWriter()
        asyncio.run(_write_response(w, resp, extra_headers={"X-Request-Id": "proxy-new"}))
        hdr, _ = bytes(w.buf).split(b"\r\n\r\n", 1)
        self.assertEqual(hdr.lower().count(b"x-request-id:"), 1)
        self.assertIn(b"X-Request-Id: proxy-new", hdr)

    def test_usage_tokens_latency_and_debug_hot_reload(self):
        import server as _srv
        from gateways.usage import NormalizedUsage
        from gateways import usage_store as _ustore

        with tempfile.TemporaryDirectory() as tmpdir:
            old_db = _ustore.USAGE_DB_PATH
            _ustore.USAGE_DB_PATH = str(Path(tmpdir) / "usage.db")
            old_targets_accum = dict(_srv._TODAY_ACCUM["targets"])
            old_models_accum = dict(_srv._TODAY_ACCUM["models"])
            old_agg_accum = dict(_srv._AGGREGATOR_ACCUM)
            try:
                _srv._TODAY_ACCUM["targets"].clear()
                _srv._TODAY_ACCUM["models"].clear()
                _srv._AGGREGATOR_ACCUM.clear()
                _ustore.init_db()

                _srv._bump_model_tokens(
                    "copilot-test", "gpt-5",
                    NormalizedUsage(input_total=120, output_total=45),
                )
                self.assertEqual(_srv._flush_usage_accum(_ustore), 1)
                trend = _ustore.get_trend(1)
                day_row = next(iter(trend.values()))
                self.assertEqual(day_row["prompt_tokens"], 120)
                self.assertEqual(day_row["completion_tokens"], 45)

                _srv._bump_aggregator_usage("agg:m", 8082, "gpt-5", "ok", None, latency_ms=250.4)
                self.assertEqual(_srv._flush_aggregator_accum(), 1)
                ag_trend = _ustore.get_aggregator_trend(1)
                ag_row = next(iter(ag_trend.values()))
                self.assertEqual(ag_row["latency_sum_ms"], 250)
                self.assertEqual(ag_row["latency_count"], 1)
            finally:
                _ustore.USAGE_DB_PATH = old_db
                _srv._TODAY_ACCUM["targets"] = old_targets_accum
                _srv._TODAY_ACCUM["models"] = old_models_accum
                _srv._AGGREGATOR_ACCUM.clear()
                _srv._AGGREGATOR_ACCUM.update(old_agg_accum)

        # Hot-reloadable server.log.debug
        orig_debug = _srv.DEBUG
        orig_root_lvl = logging.getLogger().level
        orig_srv_lvl = _srv.logger.level
        fake_cfg = {
            "targets": [],
            "server": {
                "listenPort": 8081,
                "dashboardPort": 8079,
                "log": {"debug": not orig_debug, "file": "", "retentionDays": 7, "rotateWhen": "midnight", "rotateInterval": 1},
                "cache": {"enabled": True, "maxSize": 500, "ttlSeconds": 3600, "maxItemSizeKb": 100},
            },
        }
        orig_targets = _srv._TARGETS
        orig_models_cfg = dict(_srv._MODELS_CFG)
        orig_registry = _srv._MODEL_REGISTRY
        try:
            with patch.object(_srv._cfg, "load_targets", return_value=fake_cfg), \
                 patch.object(_srv._cfg, "validate_targets", return_value=[]), \
                 patch.dict("os.environ", {}, clear=False):
                import os as _os
                saved_env = _os.environ.pop("DEBUG", None)
                try:
                    changes = asyncio.run(_srv._reload_targets())
                finally:
                    if saved_env is not None:
                        _os.environ["DEBUG"] = saved_env
            self.assertEqual(_srv.DEBUG, not orig_debug)
            self.assertIn(f"log.debug={not orig_debug}", changes)
            expected_lvl = logging.DEBUG if (not orig_debug) else logging.INFO
            self.assertEqual(logging.getLogger().level, expected_lvl)
        finally:
            _srv._TARGETS = orig_targets
            _srv._MODELS_CFG = orig_models_cfg
            _srv._MODEL_REGISTRY = orig_registry
            _srv.DEBUG = orig_debug
            logging.getLogger().setLevel(orig_root_lvl)
            _srv.logger.setLevel(orig_srv_lvl)

if __name__ == "__main__":
    unittest.main()
