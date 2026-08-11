"""Shared fixtures for fail-point regression tests (no live RPC / secrets)."""

from __future__ import annotations

import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.config import AppConfig, ExitLevel, GivebackConfig, TrailConfig
from src.positions import Position, PositionManager
from src.trader import MarkQuote, TradeResult, Trader


# Deterministic throwaway keypair bytes (64) — tests never broadcast.
_TEST_SECRET = "[" + ",".join(["1"] * 64) + "]"


def majority_live_exit_kwargs(**overrides) -> dict:
    """Single TP+35/100, SL−35/100, max_hold 12h, trail/giveback OFF (config.yaml)."""
    kw = dict(
        max_hold_hours=12.0,
        take_profit=[ExitLevel(pct=35.0, sell_remainder_pct=100.0)],
        stop_loss=[ExitLevel(pct=35.0, sell_remainder_pct=100.0)],
        trail=TrailConfig(enabled=False, arm_pct=25.0, lock_pct=0.0, drawdown_pct=18.0),
        giveback=GivebackConfig(
            enabled=False, min_peak_pct=12.0, min_age_seconds=360.0, exit_below_pct=5.0
        ),
    )
    kw.update(overrides)
    return kw


def make_config(tmp_path: Path, **overrides) -> AppConfig:
    cfg = AppConfig(
        telegram_channel="test_channel",
        dry_run=False,
        sol_spend_pct=0.4,
        sol_reserve_lamports=50_000_000,
        slippage_bps=1000,
        slippage_retry_bps=1500,
        slippage_retry2_bps=2500,
        slippage_hard_max_bps=3000,
        priority_fee_sol=0.001,
        priority_fee_multiplier=1.5,
        replacement_fee_multiplier=1.25,
        priority_fee_hard_max_sol=0.01,
        confirm_timeout_seconds=0.3,
        confirm_poll_interval=0.05,
        buy_balance_poll_interval=0.05,
        rpc_max_rps=0.0,
        skip_preflight=True,
        poll_interval_seconds=0.1,
        positions_path=tmp_path / "positions.json",
        trades_path=tmp_path / "trades.jsonl",
        ignore_existing_positions=True,
        max_concurrent_positions=1,
        entry_cooldown_seconds=0.0,
        require_pump_suffix=True,
        max_signal_age_seconds=60.0,
        max_hold_hours=0.0,  # disable time-exit in unit tests unless overridden
        take_profit=[
            ExitLevel(pct=20.0, sell_remainder_pct=50.0),
            ExitLevel(pct=35.0, sell_remainder_pct=100.0),
        ],
        stop_loss=[ExitLevel(pct=35.0, sell_remainder_pct=100.0)],
        trail=TrailConfig(enabled=True, arm_pct=25.0, lock_pct=0.0, drawdown_pct=18.0),
        giveback=GivebackConfig(
            enabled=True, min_peak_pct=12.0, min_age_seconds=360.0, exit_below_pct=5.0
        ),
        mark_cache_ttl_seconds=1.5,
        mark_near_threshold_pp=5.0,
        pump_fee_bps=100,
        mark_entry_use_wallet_cost=False,
        empty_balance_confirm_reads=3,
        assume_zero_token_balance_on_pump_buy=True,
        skip_mint_verify_for_pump=True,
        private_key=_TEST_SECRET,
        rpc_url="http://127.0.0.1:0",
        ws_rpc_url="",
    )
    for k, v in overrides.items():
        setattr(cfg, k, v)
    return cfg


def make_position(**overrides) -> Position:
    pos = Position(
        id="pos-test-1",
        token="7mQL6Stokenmintxxxxxxxxxxxxxxxxxxxxpump",
        symbol="TEST",
        route_kind="pumpportal",
        route_fee=None,
        entry_price_lamports_per_token=100.0,
        initial_amount=104_000_000,
        remaining_amount=104_000_000,
        opened_at=time.time(),
        tp_fired=[False, False],
        sl_fired=[False],
        buy_tx="SigBuyFirst111111111111111111111",
        closed=False,
        sol_in_lamports=50_000_000,
        wallet_cost_lamports=51_000_000,
        peak_pnl_pct=0.0,
    )
    for k, v in overrides.items():
        setattr(pos, k, v)
    return pos


@pytest.fixture
def cfg(tmp_path: Path) -> AppConfig:
    return make_config(tmp_path)


@pytest.fixture
def mock_client() -> MagicMock:
    client = MagicMock()
    client.token_balance = AsyncMock(return_value=104_000_000)
    client.sol_balance = AsyncMock(return_value=1_000_000_000)
    client.confirm_signature = AsyncMock(return_value=True)
    client.signature_status = AsyncMock(return_value="ok")
    client.mint_decimals = AsyncMock(return_value=6)
    client.pubkey = MagicMock()
    return client


@pytest.fixture
def trader(cfg: AppConfig, mock_client: MagicMock) -> Trader:
    return Trader(cfg, mock_client)


@pytest.fixture
def manager(cfg: AppConfig, trader: Trader) -> PositionManager:
    return PositionManager(cfg, trader, trade_log=None)


def ok_mark(price: float = 120.0, amount: int = 104_000_000) -> MarkQuote:
    return MarkQuote(
        price_lamports_per_token=price,
        sol_out_lamports=int(price * amount),
        amount=amount,
        source="jupiter",
        phase="migrated",
    )


def failed_sell(token: str = "x", reason: str = "tx_failed:slippage") -> TradeResult:
    return TradeResult(ok=False, token=token, reason=reason)
