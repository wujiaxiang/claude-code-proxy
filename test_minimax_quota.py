"""MiniMax Token Plan quota response tests. Run with .venv/bin/python test_minimax_quota.py."""

import json
from unittest.mock import AsyncMock, patch

import anyio

import server
from dashboard.api_minimax import api_minimax_quota
from gateways.minimax_quota import (
    MiniMaxModelQuota,
    MiniMaxQuota,
    MiniMaxQuotaError,
    MiniMaxQuotaWindow,
    parse_quota_response,
)


def test_parses_remaining_percent_for_both_windows_with_reset_times():
    response = {
        "base_resp": {"status_code": 0, "status_msg": "success"},
        "model_remains": [
            {
                "model_name": "general",
                "start_time": 1_800_000_000_000,
                "end_time": 1_800_018_000_000,
                "remains_time": 3_600_000,
                "current_interval_total_count": 100,
                "current_interval_usage_count": 25,
                "current_interval_remaining_percent": 75,
                "current_interval_status": 1,
                "weekly_start_time": 1_799_395_200_000,
                "weekly_end_time": 1_800_000_000_000,
                "weekly_remains_time": 86_400_000,
                "current_weekly_total_count": 1_000,
                "current_weekly_usage_count": 400,
                "current_weekly_remaining_percent": 60,
                "current_weekly_status": 1,
                "weekly_boost_permille": 1_500,
            }
        ],
    }

    quota = parse_quota_response(json.dumps(response).encode()).models[0]

    assert quota.model_name == "general"
    assert quota.interval.remaining_percent == 75
    assert quota.interval.reset_at == 1_800_018_000_000
    assert quota.weekly.remaining_percent == 90
    assert quota.weekly.reset_at == 1_800_000_000_000
    assert quota.interval.unlimited is False
    assert quota.weekly.unlimited is False
    assert quota.not_in_plan is False


def test_time_based_plan_reports_no_absolute_counts():
    response = {
        "model_remains": [
            {
                "model_name": "general",
                "current_interval_total_count": 0,
                "current_interval_usage_count": 0,
                "current_interval_remaining_percent": 88,
                "current_weekly_total_count": 0,
                "current_weekly_usage_count": 0,
                "current_weekly_remaining_percent": 92,
                "weekly_boost_permille": 1_500,
            }
        ],
    }

    quota = parse_quota_response(json.dumps(response).encode()).models[0]

    assert quota.interval.total_count is None
    assert quota.interval.used_count is None
    assert quota.weekly.total_count is None
    assert quota.weekly.used_count is None
    assert quota.interval.remaining_percent == 88
    assert quota.weekly.remaining_percent == 138


def test_count_based_plan_keeps_absolute_counts():
    response = {
        "model_remains": [
            {
                "model_name": "general",
                "current_interval_total_count": 80,
                "current_interval_usage_count": 20,
                "current_weekly_total_count": 200,
                "current_weekly_usage_count": 75,
            }
        ],
    }

    quota = parse_quota_response(json.dumps(response).encode()).models[0]

    assert quota.interval.used_count == 20
    assert quota.interval.total_count == 80
    assert quota.weekly.used_count == 75
    assert quota.weekly.total_count == 200
    assert quota.interval.remaining_percent == 75
    assert quota.weekly.remaining_percent == 62.5


def test_recognizes_weekly_unlimited_and_unavailable_plan_rows():
    response = {
        "model_remains": [
            {
                "model_name": "general",
                "current_interval_status": 3,
                "current_weekly_status": 3,
                "current_interval_total_count": 100,
                "current_weekly_total_count": 100,
            },
            {
                "model_name": "video",
                "current_interval_status": 3,
                "current_weekly_status": 3,
                "current_interval_total_count": 0,
                "current_weekly_total_count": 0,
            },
        ]
    }

    quotas = parse_quota_response(json.dumps(response).encode()).models

    assert quotas[0].interval.unlimited is False
    assert quotas[0].weekly.unlimited is True
    assert quotas[0].not_in_plan is False
    assert quotas[1].not_in_plan is True


def test_business_error_is_not_treated_as_successful_quota():
    response = {
        "base_resp": {"status_code": 2049, "status_msg": "invalid key"},
        "model_remains": [],
    }

    try:
        parse_quota_response(json.dumps(response).encode())
    except MiniMaxQuotaError as error:
        assert error.status_code == 2049
    else:
        raise AssertionError("business errors must not be rendered as an empty quota")


def test_malformed_payload_returns_a_safe_quota_error():
    try:
        parse_quota_response(b'{"model_remains": {}}')
    except MiniMaxQuotaError as error:
        assert error.status_code is None
    else:
        raise AssertionError("malformed quota payload must fail explicitly")


def test_quota_endpoint_uses_server_secret_and_never_returns_it():
    target = {
        "label": "minimax-tokenplan",
        "category": "paid",
        "handler": "passthrough",
        "targetHost": "api.minimaxi.com",
        "secretRef": "minimax_tokenplan_token",
    }
    original_targets, original_secrets = server._TARGETS, server._SECRETS
    server._TARGETS = [target]
    server._SECRETS = {"minimax_tokenplan_token": "test-subscription-secret"}
    quota = MiniMaxQuota((MiniMaxModelQuota(
        model_name="general",
        interval=MiniMaxQuotaWindow(75, 1_800_018_000_000, 3_600_000, False),
        weekly=MiniMaxQuotaWindow(60, 1_800_000_000_000, 86_400_000, False),
        not_in_plan=False,
    ),))
    try:
        with patch("dashboard.api_minimax.fetch_minimax_quota", new=AsyncMock(return_value=quota)) as fetch:
            result = anyio.run(api_minimax_quota, "minimax-tokenplan")
        fetch.assert_awaited_once_with("test-subscription-secret")
        assert result["models"][0]["interval"]["remainingPercent"] == 75
        assert result["models"][0]["weekly"]["remainingPercent"] == 60
        assert "test-subscription-secret" not in json.dumps(result)
    finally:
        server._TARGETS, server._SECRETS = original_targets, original_secrets


if __name__ == "__main__":
    tests = [
        test_parses_remaining_percent_for_both_windows_with_reset_times,
        test_time_based_plan_reports_no_absolute_counts,
        test_count_based_plan_keeps_absolute_counts,
        test_recognizes_weekly_unlimited_and_unavailable_plan_rows,
        test_business_error_is_not_treated_as_successful_quota,
        test_malformed_payload_returns_a_safe_quota_error,
        test_quota_endpoint_uses_server_secret_and_never_returns_it,
    ]
    for test in tests:
        test()
        print(f"PASS {test.__name__}")
    print(f"{len(tests)}/{len(tests)} passed")
