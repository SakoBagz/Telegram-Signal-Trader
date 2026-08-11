from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

LAMPORTS_PER_SOL = 1_000_000_000
WSOL_MINT = "So11111111111111111111111111111111111111112"
TOKEN_PROGRAM_ID = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM_ID = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"


@dataclass
class ExitLevel:
    pct: float
    sell_remainder_pct: float


@dataclass
class TrailConfig:
    """Peak-based profit protection (mark %)."""

    enabled: bool = True
    # Arm once peak mark PnL reaches this %.
    arm_pct: float = 15.0
    # Once armed, never allow mark to fall back through this floor %.
    lock_pct: float = 5.0
    # Also exit if mark drops this many points off the peak.
    drawdown_pct: float = 12.0


@dataclass
class GivebackConfig:
    """Failed-breakout cut: was green, then faded after a few minutes."""

    enabled: bool = True
    min_peak_pct: float = 12.0
    min_age_seconds: float = 360.0
    exit_below_pct: float = 5.0


@dataclass
class AppConfig:
    telegram_channel: str
    dry_run: bool
    sol_spend_pct: float
    sol_reserve_lamports: int
    slippage_bps: int
    slippage_retry_bps: int
    slippage_retry2_bps: int
    slippage_hard_max_bps: int
    priority_fee_sol: float
    priority_fee_multiplier: float
    replacement_fee_multiplier: float
    priority_fee_hard_max_sol: float
    confirm_timeout_seconds: float
    confirm_poll_interval: float
    buy_balance_poll_interval: float
    rpc_max_rps: float
    skip_preflight: bool
    poll_interval_seconds: float
    positions_path: Path
    trades_path: Path
    ignore_existing_positions: bool = True
    max_concurrent_positions: int = 0  # 0 = unlimited
    entry_cooldown_seconds: float = 0.0
    require_pump_suffix: bool = False
    # Ignore Telegram catch-up / backfill messages older than this (seconds).
    max_signal_age_seconds: float = 60.0
    max_hold_hours: float = 36.0
    take_profit: list[ExitLevel] = field(default_factory=list)
    stop_loss: list[ExitLevel] = field(default_factory=list)
    trail: TrailConfig = field(default_factory=TrailConfig)
    giveback: GivebackConfig = field(default_factory=GivebackConfig)
    # Jupiter mark cache TTL (seconds). Curve marks are not cached (1 RPC is cheap).
    mark_cache_ttl_seconds: float = 1.5
    # Force Jupiter refresh when mark PnL is within this many pp of any exit level.
    mark_near_threshold_pp: float = 5.0
    # Pump bonding-curve sell fee for local mark math (Global.fee_basis_points=100).
    pump_fee_bps: int = 100
    # Prefer wallet_cost/tokens as entry — keep false unless you accept tip/rent in entry.
    mark_entry_use_wallet_cost: bool = False
    # Consecutive successful zero-balance RPC reads required before empty-close.
    empty_balance_confirm_reads: int = 3
    pumpportal_trade_local: str = "https://pumpportal.fun/api/trade-local"
    jupiter_quote: str = "https://lite-api.jup.ag/swap/v1/quote"
    jupiter_swap: str = "https://lite-api.jup.ag/swap/v1/swap"
    telegram_api_id: int = 0
    telegram_api_hash: str = ""
    telegram_session: str = "sol_tg_copy_trader"
    private_key: str = ""
    rpc_url: str = ""
    ws_rpc_url: str = ""
    skip_mint_verify_for_pump: bool = True
    assume_zero_token_balance_on_pump_buy: bool = True

    def slippage_ladder(self) -> list[int]:
        levels = [
            self.slippage_bps,
            self.slippage_retry_bps,
            self.slippage_retry2_bps,
            self.slippage_hard_max_bps,
        ]
        out: list[int] = []
        seen: set[int] = set()
        for raw in levels:
            s = min(int(raw), self.slippage_hard_max_bps)
            if s not in seen:
                seen.add(s)
                out.append(s)
        return out

    def priority_fee_for_attempt(self, attempt: int) -> float:
        fee = self.priority_fee_sol * (self.priority_fee_multiplier ** attempt)
        fee *= self.replacement_fee_multiplier ** attempt
        return min(fee, self.priority_fee_hard_max_sol)


def _levels(raw: list[dict[str, Any]]) -> list[ExitLevel]:
    return [
        ExitLevel(pct=float(item["pct"]), sell_remainder_pct=float(item["sell_remainder_pct"]))
        for item in raw
    ]


def _trail(raw: dict[str, Any]) -> TrailConfig:
    return TrailConfig(
        enabled=bool(raw.get("enabled", True)),
        arm_pct=float(raw.get("arm_pct", 15)),
        lock_pct=float(raw.get("lock_pct", 5)),
        drawdown_pct=float(raw.get("drawdown_pct", 12)),
    )


def _giveback(raw: dict[str, Any]) -> GivebackConfig:
    return GivebackConfig(
        enabled=bool(raw.get("enabled", True)),
        min_peak_pct=float(raw.get("min_peak_pct", 12)),
        min_age_seconds=float(raw.get("min_age_seconds", 360)),
        exit_below_pct=float(raw.get("exit_below_pct", 5)),
    )


def load_config(config_path: Path | None = None) -> AppConfig:
    load_dotenv(ROOT / ".env")
    path = config_path or (ROOT / "config.yaml")
    with path.open() as f:
        raw = yaml.safe_load(f)

    trade = raw["trade"]
    monitor = raw["monitor"]
    exits = raw["exits"]
    filters = raw.get("trade_filters") or {}
    apis = raw.get("apis") or {}

    api_id = os.getenv("TELEGRAM_API_ID", "").strip()
    sol_reserve = float(trade.get("sol_reserve", 0.05))

    # Accept either naming for cache / near-threshold knobs.
    cache_ttl = monitor.get(
        "mark_cache_ttl_seconds",
        monitor.get("mark_jupiter_cache_seconds", 1.5),
    )
    near_pp = monitor.get(
        "mark_near_threshold_pp",
        monitor.get("mark_urgent_pp", 5.0),
    )

    return AppConfig(
        telegram_channel=raw["telegram"]["channel"].lstrip("@"),
        dry_run=bool(trade["dry_run"]),
        sol_spend_pct=float(trade["sol_spend_pct"]),
        sol_reserve_lamports=int(sol_reserve * LAMPORTS_PER_SOL),
        slippage_bps=int(trade["slippage_bps"]),
        slippage_retry_bps=int(trade["slippage_retry_bps"]),
        slippage_retry2_bps=int(trade.get("slippage_retry2_bps", trade["slippage_hard_max_bps"])),
        slippage_hard_max_bps=int(trade["slippage_hard_max_bps"]),
        priority_fee_sol=float(trade.get("priority_fee_sol", 0.0001)),
        priority_fee_multiplier=float(trade.get("priority_fee_multiplier", 1.5)),
        replacement_fee_multiplier=float(trade.get("replacement_fee_multiplier", 1.25)),
        priority_fee_hard_max_sol=float(trade.get("priority_fee_hard_max_sol", 0.01)),
        confirm_timeout_seconds=float(trade.get("confirm_timeout_seconds", 45)),
        confirm_poll_interval=float(trade.get("confirm_poll_interval", 0.12)),
        buy_balance_poll_interval=float(trade.get("buy_balance_poll_interval", 0.4)),
        rpc_max_rps=float(trade.get("rpc_max_rps", 12.0)),
        skip_preflight=bool(trade.get("skip_preflight", True)),
        skip_mint_verify_for_pump=bool(trade.get("skip_mint_verify_for_pump", True)),
        assume_zero_token_balance_on_pump_buy=bool(
            trade.get("assume_zero_token_balance_on_pump_buy", True)
        ),
        poll_interval_seconds=float(monitor.get("poll_interval_seconds", 0.75)),
        positions_path=ROOT / monitor.get("positions_path", "data/positions.json"),
        trades_path=ROOT / monitor.get("trades_path", "data/trades.jsonl"),
        ignore_existing_positions=bool(filters.get("ignore_existing_positions", True)),
        max_concurrent_positions=int(filters.get("max_concurrent_positions", 0)),
        entry_cooldown_seconds=float(filters.get("entry_cooldown_seconds", 0)),
        require_pump_suffix=bool(filters.get("require_pump_suffix", False)),
        max_signal_age_seconds=float(filters.get("max_signal_age_seconds", 60)),
        max_hold_hours=float(exits.get("max_hold_hours", 36)),
        take_profit=_levels(exits["take_profit"]),
        stop_loss=_levels(exits["stop_loss"]),
        trail=_trail(exits.get("trail") or {}),
        giveback=_giveback(exits.get("giveback") or {}),
        mark_cache_ttl_seconds=float(cache_ttl),
        mark_near_threshold_pp=float(near_pp),
        pump_fee_bps=int(monitor.get("pump_fee_bps", 100)),
        mark_entry_use_wallet_cost=bool(monitor.get("mark_entry_use_wallet_cost", False)),
        empty_balance_confirm_reads=max(
            1, int(monitor.get("empty_balance_confirm_reads", 3))
        ),
        pumpportal_trade_local=str(
            apis.get("pumpportal_trade_local", "https://pumpportal.fun/api/trade-local")
        ),
        jupiter_quote=str(
            apis.get("jupiter_quote", "https://lite-api.jup.ag/swap/v1/quote")
        ),
        jupiter_swap=str(
            apis.get("jupiter_swap", "https://lite-api.jup.ag/swap/v1/swap")
        ),
        telegram_api_id=int(api_id) if api_id else 0,
        telegram_api_hash=os.getenv("TELEGRAM_API_HASH", "").strip(),
        telegram_session=os.getenv("TELEGRAM_SESSION", "sol_tg_copy_trader").strip(),
        private_key=os.getenv("SOLANA_PRIVATE_KEY", "").strip(),
        rpc_url=os.getenv("RPC_URL", "https://api.mainnet-beta.solana.com").strip(),
        ws_rpc_url=os.getenv("WS_RPC_URL", "").strip(),
    )
