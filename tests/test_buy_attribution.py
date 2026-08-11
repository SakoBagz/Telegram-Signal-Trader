"""Fail points: wrong buy tx attribution, optimistic confirm, assume_zero."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from src.solana_client import BalanceReadError
from src.trader import TradeResult
from src.verifier import RouteInfo


PUMP = "7mQL6Stokenmintxxxxxxxxxxxxxxxxxxxxpump"


@pytest.mark.asyncio
async def test_failed_retry_does_not_claim_prior_fill(trader, mock_client, cfg):
    """FP3: Failed buy tx + leftover tokens from earlier attempt → not that failed tx's fill."""
    cfg.assume_zero_token_balance_on_pump_buy = True
    cfg.confirm_timeout_seconds = 0.25

    # First attempt baseline assumed 0; balance already has prior fill; this sig ERRs.
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    mock_client.sol_balance = AsyncMock(return_value=1_000_000_000)
    mock_client.signature_status = AsyncMock(return_value="err")
    mock_client.confirm_signature = AsyncMock(
        side_effect=RuntimeError("tx_failed:SigRetryFail:Custom:1")
    )

    with pytest.raises(RuntimeError, match="tx_failed"):
        await trader._await_buy_fill(
            PUMP,
            "SigRetryFail11111111111111111111",
            bal_before=0,  # stale assume_zero baseline
            sol_before=1_000_000_000,
        )


@pytest.mark.asyncio
async def test_fill_requires_signature_ok_not_just_delta(trader, mock_client):
    """FP7: Optimistic balance delta without sig OK must not claim fill."""
    mock_client.token_balance = AsyncMock(return_value=50_000_000)
    mock_client.sol_balance = AsyncMock(return_value=900_000_000)
    mock_client.signature_status = AsyncMock(return_value="pending")
    mock_client.confirm_signature = AsyncMock(return_value=False)  # timeout

    filled = await trader._await_buy_fill(
        PUMP, "SigPending111111111111111111111", bal_before=0, sol_before=1_000_000_000
    )
    assert filled is None


@pytest.mark.asyncio
async def test_fill_when_sig_ok_and_delta(trader, mock_client):
    """Happy path: delta + signature ok → fill attributed to this sig."""
    mock_client.token_balance = AsyncMock(return_value=80_000_000)
    mock_client.sol_balance = AsyncMock(return_value=900_000_000)
    mock_client.signature_status = AsyncMock(return_value="ok")
    mock_client.confirm_signature = AsyncMock(return_value=True)

    filled = await trader._await_buy_fill(
        PUMP, "SigOkFill11111111111111111111111", bal_before=0, sol_before=1_000_000_000
    )
    assert filled is not None
    amount, cost = filled
    assert amount == 80_000_000
    assert cost == 100_000_000


@pytest.mark.asyncio
async def test_retry_refreshes_baseline_so_leftover_not_delta(trader, mock_client, cfg):
    """FP3/FP12: On retry after assume_zero, baseline is re-read so leftovers aren't delta."""
    cfg.assume_zero_token_balance_on_pump_buy = True
    cfg.confirm_timeout_seconds = 0.2
    # Ladder with 2 steps so retry happens.
    cfg.slippage_bps = 1000
    cfg.slippage_retry_bps = 1500
    cfg.slippage_retry2_bps = 1500
    cfg.slippage_hard_max_bps = 1500

    # attempt0: send ok, confirm timeout, bal still 0 relative... then recovery miss
    # attempt1: bal_before refreshed to 104m; failed sig with same wallet bal → no fill
    bal_reads = [
        # attempt 0 await polls / recover
        104_000_000,
        104_000_000,
        # attempt 1 baseline refresh
        104_000_000,
        # attempt 1 await / recover
        104_000_000,
        104_000_000,
        104_000_000,
    ]
    mock_client.token_balance = AsyncMock(side_effect=bal_reads)
    mock_client.sol_balance = AsyncMock(return_value=1_000_000_000)

    async def confirm_side(sig, timeout=None):
        raise RuntimeError(f"tx_failed:{sig}:err")

    mock_client.confirm_signature = AsyncMock(side_effect=confirm_side)
    mock_client.signature_status = AsyncMock(return_value="err")

    with patch.object(
        trader, "_buy_once", new=AsyncMock(side_effect=["SigA", "SigB", "SigB2", "SigB3"])
    ):
        with patch("src.trader.find_route", new=AsyncMock(return_value=RouteInfo(kind="pumpportal"))):
            result = await trader.buy(PUMP)

    # Must not return ok with wrong attribution to failed retry.
    if result.ok:
        assert result.tx_hash != "SigB" or result.reason == "recovered_pending_sig"
        # If recovered, winning sig must be ok-status — our mock is always err, so
        # recovery should not succeed. So result must be not ok.
    assert result.ok is False


@pytest.mark.asyncio
async def test_balance_read_error_during_await_does_not_fake_fill(trader, mock_client):
    """FP7: BalanceReadError during await → continue; no phantom fill from exception."""
    mock_client.token_balance = AsyncMock(side_effect=BalanceReadError("429"))
    mock_client.sol_balance = AsyncMock(return_value=1_000_000_000)
    mock_client.signature_status = AsyncMock(return_value="pending")
    mock_client.confirm_signature = AsyncMock(return_value=False)

    filled = await trader._await_buy_fill(
        PUMP, "SigRpcFail111111111111111111111", bal_before=0, sol_before=1_000_000_000
    )
    assert filled is None


@pytest.mark.asyncio
async def test_recover_landed_buy_requires_ok_sig(trader, mock_client):
    """FP3: Orphan tokens without confirmed pending sig are not attributed."""
    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    mock_client.signature_status = AsyncMock(return_value="err")

    recovered = await trader._recover_landed_buy(
        PUMP, ["SigFail111", "SigFail222"], bal_before=0, sol_in=50_000_000
    )
    assert recovered is None


@pytest.mark.asyncio
async def test_recover_landed_buy_ok_sig(trader, mock_client):
    mock_client.token_balance = AsyncMock(return_value=104_000_000)

    async def status(sig: str) -> str:
        return "ok" if sig == "SigWin" else "err"

    mock_client.signature_status = AsyncMock(side_effect=status)

    recovered = await trader._recover_landed_buy(
        PUMP, ["SigOld", "SigWin"], bal_before=0, sol_in=50_000_000
    )
    assert recovered is not None
    assert recovered.ok is True
    assert recovered.tx_hash == "SigWin"
    assert recovered.token_amount == 104_000_000


@pytest.mark.asyncio
async def test_assume_zero_only_first_attempt_baseline(trader, mock_client, cfg):
    """FP12: assume_zero applies only to first attempt; retries re-read wallet."""
    cfg.assume_zero_token_balance_on_pump_buy = True
    cfg.confirm_timeout_seconds = 0.15
    cfg.slippage_bps = 1000
    cfg.slippage_retry_bps = 2000
    cfg.slippage_retry2_bps = 2000
    cfg.slippage_hard_max_bps = 2000

    baselines: list[int] = []

    async def track_fill(token, tx_hash, bal_before, sol_before):
        baselines.append(bal_before)
        if tx_hash.startswith("Sig1"):
            return None  # timeout → retry
        # Second attempt: leftover baseline should be 104m so delta 0 unless filled more
        return None

    mock_client.token_balance = AsyncMock(return_value=104_000_000)
    mock_client.sol_balance = AsyncMock(return_value=1_000_000_000)
    mock_client.signature_status = AsyncMock(return_value="pending")

    with patch.object(trader, "_await_buy_fill", new=AsyncMock(side_effect=track_fill)):
        with patch.object(trader, "_buy_once", new=AsyncMock(side_effect=["Sig1aaa", "Sig2bbb", "Sig2c", "Sig2d"])):
            with patch.object(trader, "_recover_landed_buy", new=AsyncMock(return_value=None)):
                with patch(
                    "src.trader.find_route",
                    new=AsyncMock(return_value=RouteInfo(kind="pumpportal")),
                ):
                    await trader.buy(PUMP)

    assert baselines, "expected at least one await_buy_fill call"
    assert baselines[0] == 0  # assume_zero first attempt
    if len(baselines) > 1:
        assert baselines[1] == 104_000_000  # refreshed on retry
