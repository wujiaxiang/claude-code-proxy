"""Task A 回归测试：_upstream_retry_delay（指数退避 + full jitter）及 _retry_upstream_send 集成。

运行：.venv/bin/python test_retry_backoff.py
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

sys.path.insert(0, str(Path(__file__).parent))

import server as _srv  # noqa: E402


def _run(coro):
    return asyncio.run(coro)


def test_delay_bounds():
    for base, cap in [(0.5, 8.0), (1.0, 8.0), (0.05, 0.2)]:
        for attempt in range(9):
            upper = min(cap, base * (2 ** attempt))
            samples = [_srv._upstream_retry_delay(attempt, base=base, cap=cap) for _ in range(200)]
            assert all(0 <= d <= upper for d in samples), (attempt, base, cap, upper, samples)
            if upper > 0:
                assert len(set(samples)) > 1, "full jitter 应产生随机分布，而非固定退避"


def test_delay_cap():
    # 未触顶时上界为 base * 2**attempt；触顶后上界恒为 cap
    with patch.object(_srv.random, "uniform", wraps=_srv.random.uniform) as uniform:
        assert _srv._upstream_retry_delay(0, base=0.5, cap=8.0) <= 0.5
        assert uniform.call_args.args[1] == 0.5
        for attempt in (4, 5, 8, 12):
            for _ in range(100):
                d = _srv._upstream_retry_delay(attempt, base=0.5, cap=8.0)
                assert 0 <= d <= 8.0
            assert uniform.call_args.args[1] == 8.0


async def _assert_retry_uses_backoff(exc_factory):
    delays = []
    real_delay = _srv._upstream_retry_delay

    def _record_delay(attempt, base=0.5, cap=8.0):
        d = real_delay(attempt, base=base, cap=cap)
        delays.append((attempt, base, cap, d))
        return d

    def _raise(*args, **kwargs):
        raise exc_factory()

    send = AsyncMock(side_effect=_raise)
    sleeps = []
    with (
        patch.object(httpx.AsyncClient, "send", send),
        patch.object(_srv, "_upstream_retry_delay", side_effect=_record_delay),
        patch.object(_srv.asyncio, "sleep", new=AsyncMock(side_effect=sleeps.append)),
    ):
        try:
            await _srv._retry_upstream_send(httpx.AsyncClient(), httpx.Request("POST", "http://example.test"))
        except type(exc_factory()):
            pass

    expected_retries = _srv._UPSTREAM_MAX_RETRIES
    assert send.await_count == expected_retries + 1, send.await_count
    assert len(delays) == expected_retries, delays
    assert len(sleeps) == expected_retries, sleeps
    assert [a for a, _, _, _ in delays] == list(range(expected_retries))
    assert all(base == _srv._UPSTREAM_RETRY_BACKOFF_BASE and cap == _srv._UPSTREAM_RETRY_BACKOFF_MAX
               for _, base, cap, _ in delays)
    assert sleeps == [d for _, _, _, d in delays]


def test_retry_uses_backoff_on_connect_timeout_and_connect_error():
    _run(_assert_retry_uses_backoff(lambda: httpx.ConnectTimeout("timeout")))
    _run(_assert_retry_uses_backoff(lambda: httpx.ConnectError("connect error")))


def test_read_timeout_not_retried_existing_condition():
    send = AsyncMock(side_effect=httpx.ReadTimeout("read timeout"))
    with patch.object(httpx.AsyncClient, "send", send), patch.object(_srv.asyncio, "sleep", new=AsyncMock()) as sleep:
        try:
            _run(_srv._retry_upstream_send(httpx.AsyncClient(), httpx.Request("POST", "http://example.test")))
        except httpx.ReadTimeout:
            pass
    assert send.await_count == 1
    assert sleep.await_count == 0


if __name__ == "__main__":
    test_delay_bounds()
    print("PASS test_delay_bounds")
    test_delay_cap()
    print("PASS test_delay_cap")
    test_retry_uses_backoff_on_connect_timeout_and_connect_error()
    print("PASS test_retry_uses_backoff_on_connect_timeout_and_connect_error")
    test_read_timeout_not_retried_existing_condition()
    print("PASS test_read_timeout_not_retried_existing_condition")
    print("ALL PASS")
