"""log_utils 脱敏单元测试（纯标准库）。
用法: .venv/bin/python test_log_utils.py
"""
import json
import unittest

from log_utils import sanitize_body_preview, sanitize_headers


class TestSanitizeHeaders(unittest.TestCase):
    def test_redacts_sensitive_headers_case_insensitively(self):
        headers = {
            "Authorization": "Bearer sk-abcdefghijklmnop",
            "x-api-key": "sk-1234567890",
            "API-KEY": "secret-api-key-value",
            "Cookie": "session=deadbeef; uid=1",
            "Content-Type": "application/json",
            "X-Request-Id": "rid-123",
        }
        out = sanitize_headers(headers)
        self.assertEqual(out["Authorization"], "Bear***")
        self.assertEqual(out["x-api-key"], "sk-1***")
        self.assertEqual(out["API-KEY"], "secr***")
        self.assertEqual(out["Cookie"], "sess***")
        self.assertEqual(out["Content-Type"], "application/json")
        self.assertEqual(out["X-Request-Id"], "rid-123")
        # 原 dict 未被修改
        self.assertEqual(headers["Authorization"], "Bearer sk-abcdefghijklmnop")

    def test_accepts_pairs_and_empty_inputs(self):
        out = sanitize_headers([("authorization", "ghp_ABCDEFG"), ("host", "127.0.0.1:8081")])
        self.assertEqual(out, {"authorization": "ghp_***", "host": "127.0.0.1:8081"})
        self.assertEqual(sanitize_headers(None), {})
        self.assertEqual(sanitize_headers({}), {})

    def test_short_and_none_values(self):
        out = sanitize_headers({"authorization": "ab", "cookie": None})
        self.assertEqual(out["authorization"], "ab***")
        self.assertIsNone(out["cookie"])


class TestSanitizeBodyPreview(unittest.TestCase):
    def test_redacts_json_token_like_fields_recursively(self):
        body = {
            "model": "claude-sonnet-5",
            "messages": [{"role": "user", "content": "hello"}],
            "access_token": "eyJhbGciOiJIUzI1NiJ9.payload",
            "refresh_token": "rt-SUPERSECRET",
            "token": "tokVALUE",
            "api_key": "sk-APIKEYVALUE",
            "secret": "mySecretValue",
            "password": "hunter2password",
            "id_token": "idTOKENVALUE",
            "copilot_custom_token": "customTOKENVALUE",
            "authorization": "Bearer xyz-secret",
        }
        out = json.loads(sanitize_body_preview(json.dumps(body, ensure_ascii=False)))
        self.assertEqual(out["model"], "claude-sonnet-5")
        self.assertEqual(out["messages"], [{"role": "user", "content": "hello"}])
        self.assertEqual(out["access_token"], "eyJh***")
        self.assertEqual(out["refresh_token"], "rt-S***")
        self.assertEqual(out["token"], "tokV***")
        self.assertEqual(out["api_key"], "sk-A***")
        self.assertEqual(out["secret"], "mySe***")
        self.assertEqual(out["password"], "hunt***")
        self.assertEqual(out["id_token"], "idTO***")
        self.assertEqual(out["copilot_custom_token"], "cust***")
        self.assertEqual(out["authorization"], "Bear***")

    def test_truncated_json_fallback(self):
        preview = (
            '{"model":"claude-sonnet-5","access_token":"eyJhbGciOiJIUzI1NiJ9",'
            '"nested":{"refresh_token":"rt-ABCDEFGH","ok":true},'
            '"custom_token":"abcd1234","token":12345678'
        )
        out = sanitize_body_preview(preview)
        self.assertIn('"model":"claude-sonnet-5"', out)
        self.assertIn('"access_token":"eyJh***"', out)
        self.assertIn('"refresh_token":"rt-A***"', out)
        self.assertIn('"custom_token":"abcd***"', out)
        self.assertIn('"token":1234***', out)
        self.assertIn('"ok":true', out)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", out)
        self.assertNotIn("rt-ABCDEFGH", out)

    def test_header_lines_in_body_preview(self):
        preview = "POST /v1/messages\nAuthorization: Bearer sk-very-secret\nX-Request-Id: rid-1\nCookie: sess=abcdef"
        out = sanitize_body_preview(preview)
        self.assertIn("Authorization: Bear***", out)
        self.assertIn("X-Request-Id: rid-1", out)
        self.assertIn("Cookie: sess***", out)
        self.assertNotIn("sk-very-secret", out)

    def test_limit_and_non_string(self):
        text = '{"access_token": "abcdefghij", "pad": "' + "z" * 100 + '"}'
        out = sanitize_body_preview(text, limit=60)
        self.assertLessEqual(len(out), 60)
        self.assertIn("abcd***", out)
        self.assertEqual(sanitize_body_preview(12345), "12345")

    def test_json_null_and_boolean_not_redacted(self):
        out = json.loads(sanitize_body_preview('{"token": null, "secret": true, "password": false}'))
        self.assertEqual(out, {"token": None, "secret": True, "password": False})


if __name__ == "__main__":
    unittest.main()
