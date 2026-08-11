"""RPC rate limiter + buy fill-wait balance throttle."""

from __future__ import annotations

import asyncio
import logging
import time
from unittest.mock import AsyncMock

import pytest

from src.rpc_limiter import (
    RpcRateLimiter,
    extract_retry_after_seconds,
    is_rate_limit_error,
    set_shared_limiter,
)
from src.solana_client import BalanceReadError


class _FakeResp:
    def __init__(self, status_code: int, retry_after: str | None = None):
        self.status_code = status_code
        self.headers = {}
        if retry_after is not None:
            self.headers["Retry-After"] = retry_after


class _HttpStatusError(Exception):
    def __init__(self, status_code: int = 429, retry_after: str | None = None):
        super().__init__(f"Client error '429 Too Many Requests'")
        self.status_code = status_code
        self.response = _FakeResp(status_code, retry_after)


def test_is_rate_limit_error_detects_429_and_wrapped():
    assert is_rate_limit_error(Exception("429 Too Many Requests"))
    assert is_rate_limit_error(_HttpStatusError())
    wrapped = RuntimeError("rpc failed")
    wrapped.__cause__ = _HttpStatusError()
    assert is_rate_limit_error(wrapped)
    assert not is_rate_limit_error(Exception("blockhash not found"))


def test_extract_retry_after_seconds():
    assert extract_retry_after_seconds(_HttpStatusError(retry_after="1.5")) == 1.5
    assert extract_retry_after_seconds(Exception("429")) is None


@pytest.mark.asyncio
async def test_limiter_spaces_requests_by_rps():
    lim = RpcRateLimiter(max_rps=20.0)  # 50ms min interval
    set_shared_limiter(lim)
    t0 = time.monotonic()
    for _ in range(3):
        await lim.acquire()
        lim.note_success()
    elapsed = time.monotonic() - t0
    # 3 acquires: first immediate, then 2 gaps >= ~0.05s → expect >= ~0.08s
    assert elapsed >= 0.08


@pytest.mark.asyncio
async def test_limiter_429_backoff_honors_retry_after():
    lim = RpcRateLimiter(max_rps=100.0, min_backoff=0.05, max_backoff=2.0)
    wait = lim.note_429(retry_after=0.15)
    assert wait == pytest.approx(0.15, abs=0.001)
    t0 = time.monotonic()
    await lim.acquire()
    assert time.monotonic() - t0 >= 0.12


@pytest.mark.asyncio
async def test_limiter_logs_429_once_per_burst(caplog):
    lim = RpcRateLimiter(max_rps=100.0, min_backoff=0.01, max_backoff=1.0, burst_log_cooldown=5.0)
    with caplog.at_level(logging.WARNING, logger="src.rpc_limiter"):
        lim.note_429(retry_after=0.01, detail="first")
        lim.note_429(retry_after=0.01, detail="second")
        lim.note_429(retry_after=0.01, detail="third")
    warnings = [r for r in caplog.records if "RPC 429" in r.getMessage()]
    assert len(warnings) == 1
    lim.note_success()
    with caplog.at_level(logging.WARNING, logger="src.rpc_limiter"):
        lim.note_429(retry_after=0.01, detail="after-recovery")
    warnings2 = [r for r in caplog.records if "RPC 429" in r.getMessage()]
    assert len(warnings2) == 2


@pytest.mark.asyncio
async def test_await_buy_fill_throttles_balance_polls(trader, mock_client, cfg):
    """Balance must not fire every confirm tick (stampede guard)."""
    cfg.confirm_timeout_seconds = 0.55
    cfg.confirm_poll_interval = 0.05
    cfg.buy_balance_poll_interval = 0.25

    mock_client.token_balance = AsyncMock(return_value=0)
    mock_client.sol_balance = AsyncMock(return_value=1_000_000_000)
    mock_client.signature_status = AsyncMock(return_value="pending")

    async def slow_confirm(sig, timeout=None):
        await asyncio.sleep(0.5)
        return False

    mock_client.confirm_signature = AsyncMock(side_effect=slow_confirm)

    filled = await trader._await_buy_fill(
        "7mQL6Stokenmintxxxxxxxxxxxxxxxxxxxxpump",
        "SigThrottle1111111111111111111111",
        bal_before=0,
        sol_before=1_000_000_000,
    )
    assert filled is None
    # ~0.5s window at 0.05 would be ~10 balance polls; at 0.25 expect ~2–3 (+0 post-path none)
    assert mock_client.token_balance.call_count <= 4
    assert mock_client.token_balance.call_count >= 1


@pytest.mark.asyncio
async def test_await_buy_fill_balance_429_still_raises_path(trader, mock_client, cfg):
    """429 BalanceReadError must not fake a fill (regression)."""
    cfg.confirm_timeout_seconds = 0.2
    cfg.confirm_poll_interval = 0.05
    cfg.buy_balance_poll_interval = 0.05
    mock_client.token_balance = AsyncMock(side_effect=BalanceReadError("429 Too Many Requests"))
    mock_client.sol_balance = AsyncMock(return_value=1_000_000_000)
    mock_client.signature_status = AsyncMock(return_value="pending")
    mock_client.confirm_signature = AsyncMock(return_value=False)

    filled = await trader._await_buy_fill(
        "7mQL6Stokenmintxxxxxxxxxxxxxxxxxxxxpump",
        "Sig429Fill11111111111111111111111",
        bal_before=0,
        sol_before=1_000_000_000,
    )
    assert filled is None
