"""Majority-live exits: single TP±35 / 100%, 12h hold, trail+giveback OFF + safety."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from src.config import GivebackConfig, TrailConfig, load_config
from src.positions import PositionManager
from src.solana_client import BalanceReadError
from src.trader import TradeResult, Trader
from tests.conftest import (
    make_config,
    make_position,
    majority_live_exit_kwargs,
    ok_mark,
)


@pytest.fixture
def majority_cfg(tmp_path: Path):
    return make_config(tmp_path, **majority_live_exit_kwargs())


@pytest.fixture
def majority_manager(majority_cfg, mock_client) -> PositionManager:
    trader = Trader(majority_cfg, mock_client)
    return PositionManager(majority_cfg, trader, trade_log=None)


def _full_sell_ok(token: str, amount: int = 104_000_000) -> TradeResult:
    return TradeResult(
        ok=True,
        token=token,
        token_amount=amount,
        sol_out_lamports=1_000_000,
        tx_hash="majoritysell",
    )


# --- c) Config loader mirrors config.yaml majority-live exits -----------------


def test_load_config_majority_live_exits():
    cfg = load_config()
    assert len(cfg.take_profit) == 1
    assert cfg.take_profit[0].pct == 35.0
    assert cfg.take_profit[0].sell_remainder_pct == 100.0
    assert len(cfg.stop_loss) == 1
    assert cfg.stop_loss[0].pct == 35.0
    assert cfg.stop_loss[0].sell_remainder_pct == 100.0
    assert cfg.trail.enabled is False
    assert cfg.giveback.enabled is False
    assert cfg.max_hold_hours == 12.0
    assert cfg.empty_balance_confirm_reads == 3


# --- 4) Disabled trail/giveback skip code paths -------------------------------


def test_trail_hit_skipped_when_disabled(majority_manager):
    pos = make_position(peak_pnl_pct=30.0, tp_fired=[False], sl_fired=[False])
    # Would be drawdown trail if enabled (peak 30, mark 10 → 20pp > 18).
    assert majority_manager._trail_hit(pos, 10.0) is None
    assert majority_manager.cfg.trail.enabled is False


def test_giveback_hit_skipped_when_disabled(majority_manager):
    pos = make_position(
        peak_pnl_pct=20.0,
        opened_at=time.time() - 10_000,
        tp_fired=[False],
        sl_fired=[False],
    )
    assert majority_manager._giveback_hit(pos, 3.0) is False
    assert majority_manager.cfg.giveback.enabled is False


def test_near_exit_ignores_trail_giveback_when_disabled(majority_manager):
    pos = make_position(peak_pnl_pct=30.0, tp_fired=[False], sl_fired=[False])
    # Far from TP35/SL−35; trail/giveback bands must not light urgent marks.
    assert majority_manager._near_exit_threshold(pos, 10.0) is False
    assert majority_manager._near_exit_threshold(pos, 4.0) is False


# --- a) Single TP35 / SL35 full exits; no giveback/trail ---------------------


@pytest.mark.asyncio
async def test_mark_plus_35_full_tp_exit_not_partial_ladder(
    majority_manager, mock_client, majority_cfg
):
    """+35% with single 100% TP → full bag sell, not 50% ladder step."""
    assert len(majority_cfg.take_profit) == 1
    assert majority_cfg.take_profit[0].sell_remainder_pct == 100.0

    pos = make_position(
        entry_price_lamports_per_token=100.0,
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    trader.executable_mark = AsyncMock(return_value=ok_mark(135.0))  # +35%
    trader.sell = AsyncMock(return_value=_full_sell_ok(pos.token))

    await majority_manager._tick()

    assert trader.sell.await_count == 1
    sold_amount = trader.sell.await_args.args[1]
    assert sold_amount == 104_000_000  # full remainder, not half
    assert pos.tp_fired == [True]
    assert len(pos.tp_fired) == 1  # no second ladder level


@pytest.mark.asyncio
async def test_mark_minus_35_full_sl(majority_manager, mock_client):
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    trader.executable_mark = AsyncMock(return_value=ok_mark(65.0))  # −35%
    trader.sell = AsyncMock(return_value=_full_sell_ok(pos.token))

    await majority_manager._tick()

    assert trader.sell.await_count == 1
    assert trader.sell.await_args.args[1] == 104_000_000
    assert pos.sl_fired == [True]


@pytest.mark.asyncio
async def test_peak_20_fade_no_giveback_when_disabled(majority_manager, mock_client):
    """Peak +20% then fade under 5% — stay open (giveback OFF)."""
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        peak_pnl_pct=20.0,
        opened_at=time.time() - 10_000,
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    trader.executable_mark = AsyncMock(return_value=ok_mark(103.0))  # +3%
    trader.sell = AsyncMock()

    await majority_manager._tick()

    trader.sell.assert_not_called()
    assert pos.closed is False
    assert pos.remaining_amount == 104_000_000


@pytest.mark.asyncio
async def test_peak_30_drawdown_no_trail_when_disabled(majority_manager, mock_client):
    """Peak +30% then −20pp drawdown — no trail exit when trail OFF."""
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        peak_pnl_pct=30.0,
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    # +10%: would be trail drawdown if enabled (30−18=12 threshold).
    trader.executable_mark = AsyncMock(return_value=ok_mark(110.0))
    trader.sell = AsyncMock()

    await majority_manager._tick()

    trader.sell.assert_not_called()
    assert pos.closed is False


@pytest.mark.asyncio
async def test_maybe_exit_skips_trail_giveback_calls_tp_only(majority_manager, mock_client):
    """Direct _maybe_exit: disabled trail/giveback do not sell; TP still can."""
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        peak_pnl_pct=40.0,
        opened_at=time.time() - 10_000,
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    trader.sell = AsyncMock(return_value=_full_sell_ok(pos.token))

    # Below TP, fade conditions — disabled protection must not fire.
    await majority_manager._maybe_exit(pos, pnl_pct=3.0, mark_source="jupiter")
    trader.sell.assert_not_called()

    await majority_manager._maybe_exit(pos, pnl_pct=35.0, mark_source="jupiter")
    assert trader.sell.await_count == 1
    assert trader.sell.await_args.args[1] == 104_000_000


@pytest.mark.asyncio
async def test_max_hold_12h_fires_time_exit(majority_manager, mock_client):
    pos = make_position(
        opened_at=time.time() - (12.5 * 3600),
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    # Mark won't be reached if time-exit runs first and succeeds.
    trader.executable_mark = AsyncMock(return_value=ok_mark(100.0))
    trader.sell = AsyncMock(return_value=_full_sell_ok(pos.token))

    await majority_manager._tick()

    assert trader.sell.await_count == 1
    assert trader.sell.await_args.args[1] == 104_000_000
    trader.executable_mark.assert_not_called()


@pytest.mark.asyncio
async def test_max_hold_under_12h_does_not_time_exit(majority_manager, mock_client):
    pos = make_position(
        opened_at=time.time() - (11.0 * 3600),
        entry_price_lamports_per_token=100.0,
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    trader.executable_mark = AsyncMock(return_value=ok_mark(110.0))  # +10%, no TP/SL
    trader.sell = AsyncMock()

    await majority_manager._tick()

    trader.sell.assert_not_called()
    assert pos.closed is False


@pytest.mark.asyncio
async def test_below_tp_no_partial_sell(majority_manager, mock_client):
    """+20% must not sell (no ladder TP20); wait for +35."""
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        tp_fired=[False],
        sl_fired=[False],
    )
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    trader.executable_mark = AsyncMock(return_value=ok_mark(120.0))
    trader.sell = AsyncMock()

    await majority_manager._tick()

    trader.sell.assert_not_called()
    assert pos.tp_fired == [False]


# --- b) Safety still holds under majority-live config -------------------------


@pytest.mark.asyncio
async def test_balance_read_error_does_not_empty_close(majority_manager, mock_client):
    pos = make_position(tp_fired=[False], sl_fired=[False])
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(
        side_effect=BalanceReadError("429 Too Many Requests")
    )

    await majority_manager._tick()

    assert pos.closed is False
    assert pos.remaining_amount == 104_000_000
    assert pos.empty_balance_streak == 0


@pytest.mark.asyncio
async def test_empty_close_needs_n_consecutive_zeros(majority_manager, mock_client, majority_cfg):
    majority_cfg.empty_balance_confirm_reads = 3
    pos = make_position(remaining_amount=0, tp_fired=[False], sl_fired=[False])
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=0)

    await majority_manager._tick()
    assert pos.closed is False
    assert pos.empty_balance_streak == 1

    await majority_manager._tick()
    assert pos.closed is False
    assert pos.empty_balance_streak == 2

    await majority_manager._tick()
    assert pos.closed is True


@pytest.mark.asyncio
async def test_failed_buy_sig_does_not_steal_prior_fill(majority_cfg, mock_client):
    """Buy attribution safety with majority-exit AppConfig loaded."""
    majority_cfg.assume_zero_token_balance_on_pump_buy = True
    majority_cfg.confirm_timeout_seconds = 0.25
    trader = Trader(majority_cfg, mock_client)

    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    mock_client.sol_balance = AsyncMock(return_value=1_000_000_000)
    mock_client.signature_status = AsyncMock(return_value="err")
    mock_client.confirm_signature = AsyncMock(
        side_effect=RuntimeError("tx_failed:SigRetryFail:Custom:1")
    )

    with pytest.raises(RuntimeError, match="tx_failed"):
        await trader._await_buy_fill(
            "7mQL6Stokenmintxxxxxxxxxxxxxxxxxxxxpump",
            "SigRetryFail11111111111111111111",
            bal_before=0,
            sol_before=1_000_000_000,
        )


@pytest.mark.asyncio
async def test_mark_failure_keeps_open_under_majority(majority_manager, mock_client):
    pos = make_position(tp_fired=[False], sl_fired=[False])
    majority_manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader = majority_manager.trader
    from src.trader import MarkQuote

    trader.executable_mark = AsyncMock(
        return_value=MarkQuote(0.0, 0, 104_000_000, "none", "unknown")
    )
    trader.sell = AsyncMock()

    await majority_manager._tick()

    assert pos.closed is False
    trader.sell.assert_not_called()


# Contrast: same fade conditions DO fire when giveback/trail enabled -----------


@pytest.mark.asyncio
async def test_giveback_would_fire_when_enabled(tmp_path, mock_client):
    cfg = make_config(
        tmp_path,
        **majority_live_exit_kwargs(
            giveback=GivebackConfig(
                enabled=True, min_peak_pct=12.0, min_age_seconds=1.0, exit_below_pct=5.0
            ),
            max_hold_hours=0.0,
        ),
    )
    trader = Trader(cfg, mock_client)
    manager = PositionManager(cfg, trader, trade_log=None)
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        peak_pnl_pct=20.0,
        opened_at=time.time() - 10,
        tp_fired=[False],
        sl_fired=[False],
    )
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader.executable_mark = AsyncMock(return_value=ok_mark(103.0))
    trader.sell = AsyncMock(return_value=_full_sell_ok(pos.token))

    await manager._tick()
    assert trader.sell.await_count >= 1


@pytest.mark.asyncio
async def test_trail_would_fire_when_enabled(tmp_path, mock_client):
    cfg = make_config(
        tmp_path,
        **majority_live_exit_kwargs(
            trail=TrailConfig(enabled=True, arm_pct=25.0, lock_pct=0.0, drawdown_pct=18.0),
            max_hold_hours=0.0,
        ),
    )
    trader = Trader(cfg, mock_client)
    manager = PositionManager(cfg, trader, trade_log=None)
    pos = make_position(
        entry_price_lamports_per_token=100.0,
        peak_pnl_pct=30.0,
        tp_fired=[False],
        sl_fired=[False],
    )
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader.executable_mark = AsyncMock(return_value=ok_mark(110.0))
    trader.sell = AsyncMock(return_value=_full_sell_ok(pos.token))

    await manager._tick()
    assert trader.sell.await_count >= 1
