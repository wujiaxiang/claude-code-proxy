"""
错误分类与 ErrorDecision / classify_error / _classify_http_error 单测。

保留原 _classify_http_error（与 server.py 同步的副本）回归用例，
并覆盖 gateways.errors 中的 ErrorDecision、ERROR_CODE_LABELS、
parse_retry_after、classify_error 全部分支与大小写不敏感 _map_upstream_error。

用法:
  .venv/bin/python test_error_classify.py
  .venv/bin/python -m pytest -q test_error_classify.py
"""

from __future__ import annotations

import re
import sys

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

from gateways.errors import (
    ERROR_CODE_LABELS,
    ErrorDecision,
    _map_upstream_error,
    classify_error,
    parse_retry_after,
)


def _classify_http_error(status_code: int) -> str:
    """与 server.py _classify_http_error 同步的副本（仅用于测试映射正确性）。"""
    if status_code == 401:
        return "401_auth"
    if status_code == 402:
        return "402_billing"
    if status_code == 403:
        return "403_forbidden"
    if status_code == 429:
        return "429_rate_limit"
    if 400 <= status_code < 500:
        return f"{status_code}_client"
    if 500 <= status_code < 600:
        return f"{status_code}_server"
    return f"http_{status_code}"


CASES = [
    (401, "401_auth"),
    (402, "402_billing"),
    (403, "403_forbidden"),
    (429, "429_rate_limit"),
    (404, "404_client"),
    (422, "422_client"),
    (500, "500_server"),
    (502, "502_server"),
    (504, "504_server"),
    (302, "http_302"),
    (0, "http_0"),
    (-1, "http_-1"),
]


def test_legacy_classify_http_error_cases():
    for code, expected in CASES:
        got = _classify_http_error(code)
        assert got == expected, f"classify({code}) -> {got!r}, expected {expected!r}"


def test_error_code_labels_covers_all_canonical_codes():
    expected_codes = {
        "400_client_error",
        "context_length_exceeded",
        "401_auth",
        "402_billing",
        "quota_text",
        "403_forbidden",
        "404_not_found",
        "408_timeout",
        "408_persistent",
        "413_payload_too_large",
        "422_validation",
        "429_rate_limit",
        "500_upstream",
        "502_bad_gateway",
        "503_unavailable",
        "504_timeout",
        "524_origin_timeout",
        "529_overloaded",
        "5xx_persistent",
        "all_pools_exhausted",
        "content_filter",
        "unclassified",
    }
    assert expected_codes.issubset(ERROR_CODE_LABELS.keys())
    for code in expected_codes:
        label = ERROR_CODE_LABELS[code]
        assert isinstance(label, str) and label.strip(), f"empty label for {code}"


def test_parse_retry_after_case_insensitive_and_clamped():
    assert parse_retry_after(None, default=3) == 3
    assert parse_retry_after({}, default=5) == 5
    assert parse_retry_after({"Retry-After": "7"}, default=3) == 7
    assert parse_retry_after({"retry-after": "0"}, default=3) == 1
    assert parse_retry_after({"RETRY-AFTER": "-10"}, default=3) == 1
    assert parse_retry_after({"Retry-After": "120"}, default=3) == 60
    assert parse_retry_after({"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}, default=4) == 4
    assert parse_retry_after({"Retry-After": "abc"}, default=None) is None


def test_classify_none_status_code():
    d = classify_error(None, "")
    assert isinstance(d, ErrorDecision)
    assert d.http_status == 502
    assert d.error_type == "api_error"
    assert d.error_code == "502_bad_gateway"
    assert d.message == "upstream connection failed"
    assert d.retry_after == 2
    assert d.pool_action == "failover_immediately"
    assert d.is_billing_quota is False

    d2 = classify_error(None, "connection reset by peer")
    assert d2.message == "connection reset by peer"


def test_classify_quota_patterns_precedence_and_2xx_guard():
    # 2xx MUST NEVER trigger quota_patterns
    d200 = classify_error(200, '{"message":"insufficient_quota"}', quota_patterns=["insufficient_quota"])
    assert d200.is_billing_quota is False
    assert d200.pool_action != "trip_port_and_failover"

    # 402 + quota pattern -> 402_billing + billing_error
    d402 = classify_error(402, '{"error":{"message":"Quota exceeded"}}', quota_patterns=["quota exceeded"])
    assert d402 == ErrorDecision(
        http_status=402,
        error_type="billing_error",
        error_code="402_billing",
        message="Quota exceeded",
        retry_after=None,
        pool_action="trip_port_and_failover",
        is_billing_quota=True,
    )

    # 429 + quota pattern (re.Pattern) -> preserve 429, error_code=quota_text, trip_port_and_failover
    d429 = classify_error(
        429,
        '{"error":{"message":"You exceeded your current quota"}}',
        quota_patterns=[re.compile(r"current quota", re.IGNORECASE)],
    )
    assert d429.http_status == 429
    assert d429.error_type == "rate_limit_error"
    assert d429.error_code == "quota_text"
    assert d429.pool_action == "trip_port_and_failover"
    assert d429.is_billing_quota is True

    # 400 / 401 / 403 / 500 / 502 / 503 / unmapped 520 also honor quota_patterns
    for code, expected_type in [(400, "invalid_request_error"), (401, "authentication_error"), (403, "permission_error"), (500, "api_error"), (502, "api_error"), (503, "overloaded_error"), (520, "api_error")]:
        dq = classify_error(code, "balance is insufficient", quota_patterns=["balance is insufficient"])
        assert dq.http_status == code
        assert dq.error_type == expected_type
        assert dq.error_code == "quota_text"
        assert dq.pool_action == "trip_port_and_failover"
        assert dq.is_billing_quota is True

    # 404 / 408 / 413 / 422 / 504 / 524 / 529 are mapped non-2xx outside quota check set
    d404 = classify_error(404, "quota exceeded", quota_patterns=["quota exceeded"])
    assert d404.is_billing_quota is False
    assert d404.error_code == "404_not_found"


def test_classify_400_subtypes():
    d_ctx = classify_error(400, '{"error":{"message":"This model maximum context length is 8192 tokens"}}')
    assert d_ctx.http_status == 400
    assert d_ctx.error_type == "invalid_request_error"
    assert d_ctx.error_code == "context_length_exceeded"
    assert d_ctx.pool_action == "pass_through"

    d_ctx2 = classify_error(400, '{"error":{"code":"context_length_exceeded","message":"too long"}}')
    assert d_ctx2.error_code == "context_length_exceeded"

    d_ctx3 = classify_error(400, "input exceeds the context window of this model")
    assert d_ctx3.error_code == "context_length_exceeded"

    for phrase in [
        "Over Capacity",
        "ResourceExhausted",
        "resource_exhausted",
        "rate_limit_exceeded",
        "TOO_MANY_REQUESTS",
    ]:
        d_rl = classify_error(400, phrase, headers={"Retry-After": "9"})
        assert d_rl.http_status == 429
        assert d_rl.error_type == "rate_limit_error"
        assert d_rl.error_code == "429_rate_limit"
        assert d_rl.retry_after == 9
        assert d_rl.pool_action == "failover_immediately"

    d_other = classify_error(400, '{"error":{"message":"unsupported parameter"}}')
    assert d_other.http_status == 400
    assert d_other.error_type == "invalid_request_error"
    assert d_other.error_code == "400_client_error"
    assert d_other.pool_action == "failover_immediately"


def test_classify_standard_status_codes():
    assert classify_error(401, "bad key") == ErrorDecision(
        401, "authentication_error", "401_auth", "bad key", None, "failover_immediately", False
    )
    assert classify_error(402, "no credit") == ErrorDecision(
        402, "billing_error", "402_billing", "no credit", None, "trip_port_and_failover", True
    )
    assert classify_error(403, "waf block") == ErrorDecision(
        403, "permission_error", "403_forbidden", "waf block", None, "failover_immediately", False
    )
    assert classify_error(404, "missing") == ErrorDecision(
        404, "not_found_error", "404_not_found", "missing", None, "pass_through", False
    )
    assert classify_error(408, "timeout") == ErrorDecision(
        408, "timeout_error", "408_timeout", "timeout", 1, "retry_same_then_failover", False
    )
    assert classify_error(408, "timeout", headers={"Retry-After": "8"}).retry_after == 8
    assert classify_error(413, "too big") == ErrorDecision(
        413, "request_too_large", "413_payload_too_large", "too big", None, "pass_through", False
    )
    assert classify_error(422, "bad schema") == ErrorDecision(
        422, "invalid_request_error", "422_validation", "bad schema", None, "pass_through", False
    )
    assert classify_error(429, "slow down") == ErrorDecision(
        429, "rate_limit_error", "429_rate_limit", "slow down", 3, "failover_immediately", False
    )
    assert classify_error(504, "gw timeout") == ErrorDecision(
        504, "timeout_error", "504_timeout", "gw timeout", None, "failover_immediately", False
    )
    assert classify_error(524, "origin timeout") == ErrorDecision(
        504, "timeout_error", "524_origin_timeout", "origin timeout", None, "failover_immediately", False
    )
    assert classify_error(529, "overloaded") == ErrorDecision(
        529, "overloaded_error", "529_overloaded", "overloaded", 5, "failover_immediately", False
    )
    assert classify_error(529, "overloaded", headers={"Retry-After": "12"}).retry_after == 12


def test_classify_500_502_503_normal_and_rate_limit_promotion():
    d500 = classify_error(500, "internal error")
    assert (d500.http_status, d500.error_type, d500.error_code, d500.retry_after, d500.pool_action) == (
        500, "api_error", "500_upstream", None, "retry_same_then_failover"
    )
    d502 = classify_error(502, "bad gw")
    assert (d502.http_status, d502.error_type, d502.error_code, d502.retry_after, d502.pool_action) == (
        502, "api_error", "502_bad_gateway", 2, "retry_same_then_failover"
    )
    d503 = classify_error(503, "unavailable")
    assert (d503.http_status, d503.error_type, d503.error_code, d503.retry_after, d503.pool_action) == (
        503, "overloaded_error", "503_unavailable", 5, "retry_same_then_failover"
    )
    # Never hardcode "Upstream temporarily over capacity."
    assert d503.message != "Upstream temporarily over capacity."

    for code in (500, 502, 503):
        promoted = classify_error(code, '{"message":"Upstream is over capacity right now"}', headers={"retry-after": "7"})
        assert promoted.http_status == 429
        assert promoted.error_type == "rate_limit_error"
        assert promoted.error_code == "429_rate_limit"
        assert promoted.retry_after == 7
        assert promoted.pool_action == "failover_immediately"


def test_classify_unmapped_status_and_message_extraction_redaction():
    d_unmapped = classify_error(520, "cloudflare glitch")
    assert d_unmapped == ErrorDecision(
        520, "api_error", "unclassified", "cloudflare glitch", None, "pass_through", False
    )

    # Unmapped status with recognizable auth/rate-limit pattern
    d_auth = classify_error(520, '{"error":{"message":"INVALID API KEY provided"}}')
    assert d_auth.http_status == 401
    assert d_auth.error_code == "401_auth"
    assert d_auth.pool_action == "failover_immediately"

    # Message extraction from detail, message, error.message + redaction + 300 char limit
    d_detail = classify_error(400, '{"detail":"Validation failed for Bearer sk-secret1234567890"}')
    assert "sk-secret1234567890" not in d_detail.message
    assert "Bearer [REDACTED]" in d_detail.message

    d_sk = classify_error(401, '{"message":"Invalid token sk-proj-abcdef123456"}')
    assert "sk-proj-abcdef123456" not in d_sk.message

    long_text = "x" * 500
    d_long = classify_error(500, long_text)
    assert len(d_long.message) == 300


def test_map_upstream_error_case_insensitive():
    assert _map_upstream_error('{"error":{"message":"INVALID API KEY"}}') == (401, "authentication_error")
    assert _map_upstream_error("RESOURCEEXHAUSTED: limit") == (429, "rate_limit_error")
    assert _map_upstream_error('{"Error":{"type":"RATE_LIMIT_ERROR"}}') == (429, "rate_limit_error")


def test_classify_context_length_extended_phrases_and_tpm_guard():
    positive_bodies = [
        "prompt is too long: 210000 tokens > 200000 maximum",
        "maximum context length is 128000 tokens",
        "input is too long for requested model",
        "exceeds max_prompt_tokens (272000)",
        "input token count exceeds the maximum",
        "Please reduce the length of the messages",
        "Your input exceeds the context window of this model. Please adjust your input and try again.",
        "context_window_exceeded: request exceeds model limit",
    ]
    for body in positive_bodies:
        d = classify_error(400, body)
        assert d.http_status == 400, f"{body!r} -> {d}"
        assert d.error_type == "invalid_request_error", f"{body!r} -> {d}"
        assert d.error_code == "context_length_exceeded", f"{body!r} -> {d}"
        assert d.pool_action == "pass_through", f"{body!r} -> {d}"

    # Negative guard: TPM rate limit MUST NOT be misclassified as context_length_exceeded
    d_tpm = classify_error(400, "Rate limit exceeded: too many tokens per minute")
    assert d_tpm.http_status == 429, d_tpm
    assert d_tpm.error_type == "rate_limit_error", d_tpm
    assert d_tpm.error_code == "429_rate_limit", d_tpm
    assert d_tpm.error_code != "context_length_exceeded", d_tpm


def test_parse_retry_after_float_and_http_date():
    # Float seconds (math.ceil) + clamped to [min_s, max_s]
    assert parse_retry_after({"Retry-After": "1.2"}, default=3) == 2
    assert parse_retry_after({"Retry-After": "0.1"}, default=3) == 1
    assert parse_retry_after({"Retry-After": "2.0"}, default=3) == 2
    assert parse_retry_after({"Retry-After": "59.1"}, default=3) == 60
    assert parse_retry_after({"Retry-After": "60.5"}, default=3) == 60
    assert parse_retry_after({"Retry-After": "nan"}, default=4) == 4
    assert parse_retry_after({"Retry-After": "inf"}, default=4) == 4

    # Future HTTP-date -> ceiling delta seconds, clamped
    future_15 = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=15), usegmt=True)
    got_15 = parse_retry_after({"Retry-After": future_15}, default=3)
    assert got_15 is not None and 13 <= got_15 <= 16, got_15

    future_300 = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=300), usegmt=True)
    assert parse_retry_after({"Retry-After": future_300}, default=3) == 60

    # Past HTTP-date -> falls back to default
    past_10 = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=10), usegmt=True)
    assert parse_retry_after({"Retry-After": past_10}, default=4) == 4


def main() -> int:
    tests = [
        test_legacy_classify_http_error_cases,
        test_error_code_labels_covers_all_canonical_codes,
        test_parse_retry_after_case_insensitive_and_clamped,
        test_parse_retry_after_float_and_http_date,
        test_classify_none_status_code,
        test_classify_quota_patterns_precedence_and_2xx_guard,
        test_classify_400_subtypes,
        test_classify_standard_status_codes,
        test_classify_500_502_503_normal_and_rate_limit_promotion,
        test_classify_unmapped_status_and_message_extraction_redaction,
        test_map_upstream_error_case_insensitive,
        test_classify_context_length_extended_phrases_and_tpm_guard,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
            print(f"PASS {fn.__name__}")
        except Exception as exc:
            print(f"FAIL {fn.__name__}: {exc}")
            failed += 1
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
