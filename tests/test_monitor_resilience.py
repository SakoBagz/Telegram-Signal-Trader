"""Fail points: mark failures, sell failures, giveback/TP recovery, monitor loop."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock

import pytest

from src.solana_client import BalanceReadError
from src.trader import MarkQuote, TradeResult
from tests.conftest import make_position, ok_mark


@pytest.mark.asyncio
async def test_mark_failure_keeps_position_open(manager, mock_client, trader):
    """FP5: Mark price None/zero/exception → no empty-close; stay open; exits wait."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader.executable_mark = AsyncMock(
        return_value=MarkQuote(0.0, 0, 104_000_000, "none", "unknown")
    )
    trader.sell = AsyncMock()

    await manager._tick()

    assert pos.closed is False
    trader.sell.assert_not_called()


@pytest.mark.asyncio
async def test_mark_exception_in_tick_keeps_open(manager, mock_client, trader):
    """FP5/FP11: Exception during mark evaluation must not close the bag."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader.executable_mark = AsyncMock(side_effect=RuntimeError("jupiter 429"))
    trader.sell = AsyncMock()

    await manager._tick()
    assert pos.closed is False
    trader.sell.assert_not_called()


@pytest.mark.asyncio
async def test_monitor_loop_survives_tick_exception(manager, mock_client, trader):
    """FP11: Monitor loop catches tick failures and continues."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)

    calls = {"n": 0}

    async def flaky_tick():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("helius intermittent")
        manager._stop.set()

    manager._tick = flaky_tick  # type: ignore[method-assign]
    manager.cfg.poll_interval_seconds = 0.01
    await manager._loop()
    assert calls["n"] >= 2
    assert pos.closed is False


@pytest.mark.asyncio
async def test_failed_sell_keeps_position_open_and_retries(manager, mock_client, trader):
    """FP6: Sell fails → position stays open; not marked closed."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader.sell = AsyncMock(
        return_value=TradeResult(ok=False, token=pos.token, reason="tx_failed:slippage")
    )

    await manager._sell_all(pos, reason="sl", pnl_pct=-40.0)

    assert pos.closed is False
    assert pos.remaining_amount == 104_000_000
    assert pos.sell_fail_streak >= 1
    assert pos.next_sell_at > 0


@pytest.mark.asyncio
async def test_tp_evaluates_after_mark_recovers(manager, mock_client, trader):
    """FP9: After transient mark failure, recovered marks still fire TP/SL."""
    pos = make_position(entry_price_lamports_per_token=100.0)
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)

    marks = [
        MarkQuote(0.0, 0, 104_000_000, "none", "unknown"),  # fail
        ok_mark(160.0),  # +60% → hits TP1 (20%) then TP2 depends on sells
    ]
    trader.executable_mark = AsyncMock(side_effect=marks)
    trader.sell = AsyncMock(
        return_value=TradeResult(
            ok=True,
            token=pos.token,
            token_amount=52_000_000,
            sol_out_lamports=5_000_000,
            tx_hash="tpsell",
        )
    )
    # After partial TP sell, remaining still > 0
    mock_client.token_balance = AsyncMock(return_value=52_000_000)

    await manager._tick()
    assert pos.closed is False
    # mark recovered path: need balance for first tick with zero mark — still open
    # Second tick with good mark
    trader.executable_mark = AsyncMock(return_value=ok_mark(160.0, amount=52_000_000))
    mock_client.token_balance = AsyncMock(return_value=52_000_000)
    await manager._tick()
    # At least one TP level should have attempted a sell
    assert trader.sell.await_count >= 1 or any(pos.tp_fired)


@pytest.mark.asyncio
async def test_giveback_after_transient_failures(manager, mock_client, trader, cfg):
    """FP9: Giveback evaluates once marks recover and age/peak conditions met."""
    cfg.giveback.min_age_seconds = 1.0
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        peak_pnl_pct=20.0,
        opened_at=time.time() - 10,
    )
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    # Mark faded under exit_below_pct (5%)
    trader.executable_mark = AsyncMock(return_value=ok_mark(103.0))  # +3%
    trader.sell = AsyncMock(
        return_value=TradeResult(
            ok=True, token=pos.token, token_amount=104_000_000, sol_out_lamports=1, tx_hash="gb"
        )
    )
    # Post-sell still has tokens so not closed falsely
    mock_client.token_balance = AsyncMock(side_effect=[104_000_000, 104_000_000])

    await manager._tick()
    # Giveback should trigger sell_all
    assert trader.sell.await_count >= 1
    assert pos.closed is False  # tokens remain


@pytest.mark.asyncio
async def test_sol_out_zero_with_tokens_remaining_not_empty_close(manager, mock_client, trader):
    """FP10: sol_out=0 accounting race must not empty-close if tokens remain."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=90_000_000)
    trader.sell = AsyncMock(
        return_value=TradeResult(
            ok=True,
            token=pos.token,
            token_amount=14_000_000,
            sol_out_lamports=0,
            tx_hash="race",
            value_estimated=True,
        )
    )

    await manager._fire_levels(pos, pnl_pct=25.0, kind="tp")

    assert pos.closed is False
    assert pos.remaining_amount == 90_000_000


@pytest.mark.asyncio
async def test_balance_error_during_tp_does_not_close(manager, mock_client, trader):
    """FP1 via TP path: RPC failure while sizing TP sell → stay open."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(side_effect=BalanceReadError("429"))
    trader.sell = AsyncMock()

    await manager._fire_levels(pos, pnl_pct=50.0, kind="tp")

    assert pos.closed is False
    trader.sell.assert_not_called()
