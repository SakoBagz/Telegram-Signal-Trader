"""Fail points: false empty-close, consecutive zeros, tokens remaining."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from src.solana_client import BalanceReadError
from src.trader import TradeResult
from tests.conftest import make_position, ok_mark


@pytest.mark.asyncio
async def test_rpc_429_does_not_empty_close(manager, mock_client):
    """FP1: Balance RPC error/429 must NOT empty-close; keep position open."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(
        side_effect=BalanceReadError("429 Too Many Requests")
    )

    await manager._tick()

    assert pos.closed is False
    assert pos.remaining_amount == 104_000_000
    assert pos.empty_balance_streak == 0


@pytest.mark.asyncio
async def test_rpc_error_then_balance_recovers_stays_open(manager, mock_client, trader):
    """FP1/FP11: error then successful non-zero read — never closed; exits can run."""
    pos = make_position()
    manager.positions[pos.id] = pos

    mock_client.token_balance = AsyncMock(
        side_effect=[
            BalanceReadError("429"),
            104_000_000,
        ]
    )
    trader.executable_mark = AsyncMock(return_value=ok_mark(80.0))  # below TP
    trader.sell = AsyncMock()

    await manager._tick()  # error — keep open
    assert pos.closed is False

    await manager._tick()  # balance ok
    assert pos.closed is False
    assert pos.remaining_amount == 104_000_000
    trader.sell.assert_not_called()


@pytest.mark.asyncio
async def test_true_zero_closes_only_after_n_successful_reads(manager, mock_client, cfg):
    """FP2: True zero after sell — empty-close only after consecutive successful zeros."""
    cfg.empty_balance_confirm_reads = 3
    pos = make_position(remaining_amount=0)
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=0)

    await manager._tick()
    assert pos.closed is False
    assert pos.empty_balance_streak == 1

    await manager._tick()
    assert pos.closed is False
    assert pos.empty_balance_streak == 2

    await manager._tick()
    assert pos.closed is True


@pytest.mark.asyncio
async def test_transient_zero_then_real_balance_resets_streak(manager, mock_client, trader):
    """FP2: Flaky 0 then real bag → streak resets; position stays open."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(side_effect=[0, 104_000_000])
    trader.executable_mark = AsyncMock(return_value=ok_mark(80.0))
    trader.sell = AsyncMock()

    await manager._tick()
    assert pos.closed is False
    assert pos.empty_balance_streak == 1

    await manager._tick()
    assert pos.closed is False
    assert pos.empty_balance_streak == 0
    assert pos.remaining_amount == 104_000_000


@pytest.mark.asyncio
async def test_zero_interrupted_by_rpc_error_resets_streak(manager, mock_client):
    """FP1/FP2: 0, 0, then 429 — must not close; streak resets."""
    pos = make_position(remaining_amount=0)
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(
        side_effect=[0, 0, BalanceReadError("helius 429"), 0, 0, 0]
    )

    await manager._tick()
    await manager._tick()
    assert pos.empty_balance_streak == 2
    assert pos.closed is False

    await manager._tick()  # 429
    assert pos.empty_balance_streak == 0
    assert pos.closed is False

    await manager._tick()
    await manager._tick()
    await manager._tick()
    assert pos.closed is True


@pytest.mark.asyncio
async def test_never_close_while_tokens_remain_via_sell_all(manager, mock_client, trader):
    """FP4: Position must not close while wallet still holds tokens."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    trader.sell = AsyncMock(
        return_value=TradeResult(
            ok=True,
            token=pos.token,
            token_amount=50_000_000,
            sol_out_lamports=0,  # FP10: sol_out race
            tx_hash="sellsig",
            value_estimated=True,
        )
    )

    await manager._sell_all(pos, reason="sl", pnl_pct=-40.0)

    assert pos.closed is False
    assert pos.remaining_amount == 104_000_000


@pytest.mark.asyncio
async def test_post_sell_balance_rpc_fail_keeps_open(manager, mock_client, trader):
    """FP4/FP6: Successful sell + post-sell RPC fail → stay open until confirmed empty."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(
        side_effect=[104_000_000, BalanceReadError("429 after sell")]
    )
    trader.sell = AsyncMock(
        return_value=TradeResult(
            ok=True, token=pos.token, token_amount=104_000_000, sol_out_lamports=10, tx_hash="s"
        )
    )

    await manager._sell_all(pos, reason="tp", pnl_pct=40.0)

    assert pos.closed is False
    assert pos.empty_balance_streak == 0


@pytest.mark.asyncio
async def test_sell_all_rpc_fail_on_size_does_not_empty_close(manager, mock_client, trader):
    """FP1 via _sell_all: cannot size sell on RPC error → no empty-close."""
    pos = make_position()
    manager.positions[pos.id] = pos
    mock_client.token_balance = AsyncMock(side_effect=BalanceReadError("429"))
    trader.sell = AsyncMock()

    await manager._sell_all(pos, reason="trail", pnl_pct=5.0)

    assert pos.closed is False
    trader.sell.assert_not_called()
