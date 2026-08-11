from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import asdict, dataclass, field

from .config import AppConfig, ExitLevel
from .solana_client import BalanceReadError, lamports_to_sol
from .trade_log import TradeLog
from .trader import MarkQuote, Trader
from .verifier import RouteInfo

logger = logging.getLogger(__name__)


@dataclass
class Position:
    id: str
    token: str
    symbol: str
    route_kind: str
    route_fee: int | None
    entry_price_lamports_per_token: float
    initial_amount: int
    remaining_amount: int
    opened_at: float
    tp_fired: list[bool] = field(default_factory=list)
    sl_fired: list[bool] = field(default_factory=list)
    buy_tx: str = ""
    closed: bool = False
    pair_or_pool: str = ""
    # Budgeted swap size (unchanged entry math). Used for post-exit exec PnL logging.
    sol_in_lamports: int = 0
    # Full wallet SOL drain on buy (fees/tips/rent). Logged only; not used for entry.
    wallet_cost_lamports: int = 0
    # Highest mark PnL % seen since entry (persisted for trail/giveback across restarts).
    peak_pnl_pct: float = 0.0
    # Runtime sell backoff (not persisted meaningfully — reset on load).
    next_sell_at: float = 0.0
    sell_fail_streak: int = 0
    # Consecutive successful zero-balance reads (runtime; reset on load).
    empty_balance_streak: int = 0

    def route(self) -> RouteInfo:
        return RouteInfo(kind=self.route_kind, fee=self.route_fee, pair_or_pool=self.pair_or_pool)


@dataclass
class _BalanceProbe:
    """Result of a wallet balance probe for empty-close decisions."""

    ok: bool
    balance: int = 0
    error: str = ""


# Cap backoff so volatile bags keep getting exit attempts frequently.
_SELL_BACKOFF_CAP_S = 8.0
_RUNTIME_ONLY_FIELDS = ("next_sell_at", "sell_fail_streak", "empty_balance_streak")


class PositionManager:
    def __init__(self, cfg: AppConfig, trader: Trader, trade_log: TradeLog | None = None):
        self.cfg = cfg
        self.trader = trader
        self.trade_log = trade_log
        self.positions: dict[str, Position] = {}
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    def _log(self, event: str, **fields: object) -> None:
        if self.trade_log:
            self.trade_log.write(event, dry_run=self.cfg.dry_run, **fields)

    def load(self) -> None:
        path = self.cfg.positions_path
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text())
            for item in raw.get("positions", []):
                # Back-compat if older key names appear.
                if "entry_price_lamports_per_token" not in item and "entry_price_wei_per_token" in item:
                    item["entry_price_lamports_per_token"] = item.pop("entry_price_wei_per_token")
                pos = Position(**{k: v for k, v in item.items() if k in Position.__dataclass_fields__})
                # Always allow immediate exit attempts after restart.
                pos.next_sell_at = 0.0
                pos.sell_fail_streak = 0
                pos.empty_balance_streak = 0
                if not pos.closed:
                    self.positions[pos.id] = pos
            logger.info("Loaded %s open positions", len(self.positions))
        except Exception as exc:
            logger.error("Failed to load positions: %s", exc)

    def save(self) -> None:
        path = self.cfg.positions_path
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = []
        for p in self.positions.values():
            if p.closed:
                continue
            d = asdict(p)
            for k in _RUNTIME_ONLY_FIELDS:
                d.pop(k, None)
            rows.append(d)
        payload = {"positions": rows}
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        tmp.replace(path)

    def has_token(self, token: str) -> bool:
        return any(p.token == token and not p.closed for p in self.positions.values())

    def open_count(self) -> int:
        return sum(1 for p in self.positions.values() if not p.closed)

    def last_entry_at(self) -> float | None:
        opened = [p.opened_at for p in self.positions.values() if p.opened_at]
        return max(opened) if opened else None

    async def open_from_buy(
        self,
        token: str,
        symbol: str,
        route_kind: str,
        route_fee: int | None,
        entry_price: float,
        amount: int,
        buy_tx: str,
        pair_or_pool: str = "",
        sol_in_lamports: int | None = None,
        wallet_cost_lamports: int | None = None,
        message_id: int | None = None,
    ) -> Position:
        async with self._lock:
            cost = int(wallet_cost_lamports or 0)
            # Prefer wallet_cost/tokens for mark PnL when available.
            if (
                self.cfg.mark_entry_use_wallet_cost
                and cost > 0
                and amount > 0
            ):
                entry_price = cost / amount
            pos = Position(
                id=str(uuid.uuid4()),
                token=token,
                symbol=symbol,
                route_kind=route_kind,
                route_fee=route_fee,
                entry_price_lamports_per_token=entry_price,
                initial_amount=amount,
                remaining_amount=amount,
                opened_at=time.time(),
                tp_fired=[False] * len(self.cfg.take_profit),
                sl_fired=[False] * len(self.cfg.stop_loss),
                buy_tx=buy_tx,
                pair_or_pool=pair_or_pool,
                sol_in_lamports=int(sol_in_lamports or 0),
                wallet_cost_lamports=cost,
            )
            self.positions[pos.id] = pos
            self.save()
            self._log(
                "buy",
                position_id=pos.id,
                token=token,
                symbol=symbol,
                route=route_kind,
                fee=route_fee,
                sol_in_lamports=sol_in_lamports,
                value_sol=lamports_to_sol(sol_in_lamports),
                wallet_cost_lamports=wallet_cost_lamports or None,
                wallet_cost_sol=lamports_to_sol(wallet_cost_lamports),
                token_amount=amount,
                entry_price_lamports_per_token=entry_price,
                tx_hash=buy_tx,
                pair_or_pool=pair_or_pool,
                message_id=message_id,
            )
            logger.info(
                "Opened position %s %s amount=%s entry=%s wallet_cost_sol=%s",
                pos.symbol,
                pos.token,
                amount,
                entry_price,
                lamports_to_sol(wallet_cost_lamports),
            )
            return pos

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop.clear()
            self._task = asyncio.create_task(self._loop(), name="position-monitor")

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await asyncio.wait([self._task], timeout=5)

    async def _loop(self) -> None:
        logger.info("Position monitor started (interval=%ss)", self.cfg.poll_interval_seconds)
        while not self._stop.is_set():
            try:
                await self._tick()
            except Exception as exc:
                logger.exception("monitor tick failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    async def _mark_amount(self, pos: Position) -> int:
        """Token size used for executable marks (prefer remaining bag)."""
        rem = max(int(pos.remaining_amount), 0)
        if rem > 0:
            return rem
        probe = await self._probe_token_balance(pos)
        if not probe.ok:
            return 0
        return probe.balance

    def _near_exit_threshold(self, pos: Position, pnl_pct: float) -> bool:
        """True when mark is within near-threshold band of any armed exit level."""
        band = float(
            getattr(self.cfg, "mark_near_threshold_pp", None)
            or getattr(self.cfg, "mark_urgent_pp", None)
            or 5.0
        )
        for i, level in enumerate(self.cfg.take_profit):
            fired = pos.tp_fired[i] if i < len(pos.tp_fired) else False
            if fired:
                continue
            if abs(pnl_pct - level.pct) <= band:
                return True
        for i, level in enumerate(self.cfg.stop_loss):
            fired = pos.sl_fired[i] if i < len(pos.sl_fired) else False
            if fired:
                continue
            if abs(pnl_pct - (-level.pct)) <= band:
                return True
        trail = self.cfg.trail
        if trail.enabled:
            peak = float(pos.peak_pnl_pct or 0.0)
            if peak >= trail.arm_pct:
                if abs(pnl_pct - trail.lock_pct) <= band:
                    return True
                dd_level = peak - trail.drawdown_pct
                if abs(pnl_pct - dd_level) <= band:
                    return True
        gb = self.cfg.giveback
        if gb.enabled and float(pos.peak_pnl_pct or 0.0) >= gb.min_peak_pct:
            if abs(pnl_pct - gb.exit_below_pct) <= band:
                return True
        return False

    async def _current_mark(self, pos: Position) -> MarkQuote:
        amount = await self._mark_amount(pos)
        if amount <= 0:
            return MarkQuote(0.0, 0, 0, "none", "unknown")
        # First pass may use Jupiter cache; near a threshold → force refresh.
        quote = await self.trader.executable_mark(pos.token, amount, urgent=False)
        if quote.price_lamports_per_token <= 0 or pos.entry_price_lamports_per_token <= 0:
            return quote
        pnl_pct = ((quote.price_lamports_per_token / pos.entry_price_lamports_per_token) - 1.0) * 100.0
        if self._near_exit_threshold(pos, pnl_pct) and quote.source in (
            "jupiter",
            "jupiter_cache",
        ):
            quote = await self.trader.executable_mark(pos.token, amount, urgent=True)
        return quote

    async def _tick(self) -> None:
        async with self._lock:
            open_ids = [pid for pid, p in self.positions.items() if not p.closed]

        for pid in open_ids:
            pos = self.positions.get(pid)
            if not pos or pos.closed:
                continue

            # Auto-close if bag already gone (manual sell / prior recovered fill).
            # Never empty-close on RPC failure or a single flaky zero read.
            if not self.cfg.dry_run:
                if await self._maybe_close_if_empty(pos, reason="wallet_balance_zero"):
                    continue
            elif pos.remaining_amount <= 0:
                async with self._lock:
                    pos.closed = True
                    self.save()
                continue

            if pos.remaining_amount <= 0:
                # Zero confirmed this tick but not yet at N consecutive — hold.
                continue

            if await self._maybe_time_exit(pos):
                continue

            if pos.entry_price_lamports_per_token <= 0:
                continue

            try:
                mark = await self._current_mark(pos)
            except Exception as exc:
                logger.warning(
                    "Mark failed for %s — keeping position open (will retry): %s",
                    pos.symbol or pos.token,
                    exc,
                )
                continue
            price = mark.price_lamports_per_token
            if price <= 0:
                logger.warning(
                    "No mark price for %s — TP/SL cannot evaluate (will retry) source=%s",
                    pos.symbol or pos.token,
                    mark.source,
                )
                continue
            pnl_pct = ((price / pos.entry_price_lamports_per_token) - 1.0) * 100.0
            if pnl_pct > pos.peak_pnl_pct:
                prev = float(pos.peak_pnl_pct or 0.0)
                async with self._lock:
                    pos.peak_pnl_pct = pnl_pct
                    # Persist sparingly — every >=1pp lift or first arm-threshold cross.
                    if (pnl_pct - prev) >= 1.0 or (
                        prev < self.cfg.trail.arm_pct <= pnl_pct
                    ):
                        self.save()
                if (pnl_pct - prev) >= 1.0 or prev < self.cfg.trail.arm_pct <= pnl_pct:
                    logger.info(
                        "Peak mark %s pnl=%.2f%% (was %.2f%%) source=%s",
                        pos.symbol or pos.token,
                        pnl_pct,
                        prev,
                        mark.source,
                    )
            logger.debug(
                "Mark %s price=%s entry=%s pnl=%.2f%% peak=%.2f%% source=%s phase=%s",
                pos.symbol or pos.token,
                price,
                pos.entry_price_lamports_per_token,
                pnl_pct,
                pos.peak_pnl_pct,
                mark.source,
                mark.phase,
            )
            await self._maybe_exit(pos, pnl_pct, mark_source=mark.source)

    def _exec_pnl_pct(self, pos: Position, sol_out_lamports: int) -> float | None:
        """Realized SOL PnL vs wallet cost (preferred) or budgeted sol_in. Logging only."""
        if sol_out_lamports <= 0:
            return None
        cost = pos.wallet_cost_lamports or pos.sol_in_lamports
        if cost <= 0:
            return None
        return ((sol_out_lamports / cost) - 1.0) * 100.0

    def _note_sell_failure(self, pos: Position) -> float:
        """Backoff between exit attempts; never abandons — always retries after delay."""
        pos.sell_fail_streak = min(pos.sell_fail_streak + 1, 4)
        delay = min(_SELL_BACKOFF_CAP_S, float(2 ** (pos.sell_fail_streak - 1)))
        pos.next_sell_at = time.time() + delay
        return delay

    def _clear_sell_backoff(self, pos: Position) -> None:
        pos.sell_fail_streak = 0
        pos.next_sell_at = 0.0

    async def _probe_token_balance(self, pos: Position) -> _BalanceProbe:
        """Successful RPC → ok+balance; failure → ok=False (never fake-zero)."""
        if self.cfg.dry_run:
            return _BalanceProbe(ok=True, balance=max(int(pos.remaining_amount), 0))
        try:
            bal = await self.trader.client.token_balance(pos.token)
            return _BalanceProbe(ok=True, balance=max(int(bal), 0))
        except BalanceReadError as exc:
            logger.warning(
                "Balance read FAILED for %s — keeping position open (not empty): %s",
                pos.symbol or pos.token,
                exc,
            )
            self._log(
                "balance_read_failed",
                position_id=pos.id,
                token=pos.token,
                symbol=pos.symbol,
                error=str(exc),
            )
            return _BalanceProbe(ok=False, error=str(exc))
        except Exception as exc:
            logger.warning(
                "Balance read FAILED for %s — keeping position open (not empty): %s",
                pos.symbol or pos.token,
                exc,
            )
            self._log(
                "balance_read_failed",
                position_id=pos.id,
                token=pos.token,
                symbol=pos.symbol,
                error=str(exc),
            )
            return _BalanceProbe(ok=False, error=str(exc))

    async def _position_token_balance(self, pos: Position) -> int:
        """Wallet balance for live; simulated remaining for dry_run.

        Raises BalanceReadError (or returns probe failure via callers that use
        _probe_token_balance) — prefer _probe_token_balance / _maybe_close_if_empty
        for empty-close decisions.
        """
        if self.cfg.dry_run:
            return max(int(pos.remaining_amount), 0)
        return await self.trader.client.token_balance(pos.token)

    def _empty_confirm_needed(self) -> int:
        return max(1, int(getattr(self.cfg, "empty_balance_confirm_reads", 3) or 3))

    async def _maybe_close_if_empty(self, pos: Position, *, reason: str) -> bool:
        """Close only after N consecutive successful zero-balance reads.

        Returns True if the position was closed as empty.
        On RPC failure or transient zero, keeps the position open.
        """
        probe = await self._probe_token_balance(pos)
        if not probe.ok:
            async with self._lock:
                pos.empty_balance_streak = 0
            return False

        bal = probe.balance
        needed = self._empty_confirm_needed()
        if bal > 0:
            async with self._lock:
                pos.remaining_amount = bal
                pos.empty_balance_streak = 0
            return False

        async with self._lock:
            pos.remaining_amount = 0
            pos.empty_balance_streak = int(pos.empty_balance_streak or 0) + 1
            streak = pos.empty_balance_streak
            if streak < needed:
                self.save()
            else:
                pos.closed = True
                pos.sell_fail_streak = 0
                pos.next_sell_at = 0.0
                pos.empty_balance_streak = 0
                self.save()

        if streak < needed:
            logger.info(
                "Empty balance for %s (%s/%s consecutive successful zeros) — "
                "not closing yet reason=%s",
                pos.symbol or pos.token,
                streak,
                needed,
                reason,
            )
            self._log(
                "empty_balance_pending",
                position_id=pos.id,
                token=pos.token,
                symbol=pos.symbol,
                streak=streak,
                needed=needed,
                reason=reason,
            )
            return False

        self._log(
            "position_closed_empty",
            position_id=pos.id,
            token=pos.token,
            symbol=pos.symbol,
            reason=reason,
            confirmed_reads=needed,
        )
        logger.info(
            "Closed empty position %s after %s successful zero-balance reads (%s)",
            pos.symbol or pos.token,
            needed,
            reason,
        )
        return True

    async def _read_balance_after_sell(self, pos: Position, fallback: int) -> int:
        """Post-sell balance; on RPC failure keep prior estimate and do not close."""
        probe = await self._probe_token_balance(pos)
        if probe.ok:
            return probe.balance
        logger.warning(
            "Post-sell balance read failed for %s — leaving open until confirmed empty",
            pos.symbol or pos.token,
        )
        return max(int(fallback), 0)

    async def _apply_post_sell_balance(
        self, pos: Position, *, sold_amount: int, full_exit: bool
    ) -> int:
        """Update remaining/closed after a successful sell without false empty-close."""
        if self.cfg.dry_run:
            new_bal = 0 if full_exit else max(int(pos.remaining_amount) - sold_amount, 0)
            async with self._lock:
                pos.remaining_amount = new_bal
                pos.closed = new_bal <= 0 or full_exit
                pos.empty_balance_streak = 0
                self.save()
            return new_bal

        probe = await self._probe_token_balance(pos)
        if not probe.ok:
            # Sell landed (caller already got ok) but balance RPC failed — keep open.
            estimated = 0 if full_exit else max(int(pos.remaining_amount) - sold_amount, 0)
            async with self._lock:
                pos.remaining_amount = estimated
                pos.closed = False
                pos.empty_balance_streak = 0
                self.save()
            return estimated

        new_bal = probe.balance
        async with self._lock:
            pos.remaining_amount = new_bal
            if new_bal > 0:
                pos.empty_balance_streak = 0
                pos.closed = False
            else:
                # One successful zero — require N consecutive via monitor unless N==1.
                pos.empty_balance_streak = max(int(pos.empty_balance_streak or 0), 1)
                if pos.empty_balance_streak >= self._empty_confirm_needed():
                    pos.closed = True
                    pos.empty_balance_streak = 0
                else:
                    pos.closed = False
            self.save()
        return new_bal

    async def _maybe_time_exit(self, pos: Position) -> bool:
        max_hours = float(self.cfg.max_hold_hours or 0)
        if max_hours <= 0:
            return False
        age_hours = (time.time() - pos.opened_at) / 3600.0
        if age_hours < max_hours:
            return False

        bal = await self._probe_token_balance(pos)
        if not bal.ok:
            # Cannot confirm holdings — do not time-exit sell or empty-close.
            return False
        async with self._lock:
            pos.remaining_amount = bal.balance
            if bal.balance > 0:
                pos.empty_balance_streak = 0
        if bal.balance <= 0:
            return await self._maybe_close_if_empty(pos, reason="time_exit_balance_zero")

        now = time.time()
        if pos.next_sell_at > now:
            return False

        amount = bal.balance
        logger.info(
            "Exit TIME %s age=%.2fh >= %.2fh — selling remaining %s",
            pos.symbol or pos.token,
            age_hours,
            max_hours,
            amount,
        )
        result = await self.trader.sell(pos.token, amount, pos.route())
        if not result.ok:
            delay = self._note_sell_failure(pos)
            logger.error(
                "Time-exit sell failed for %s: %s (retry in %.1fs)",
                pos.token,
                result.reason,
                delay,
            )
            self._log(
                "sell_failed",
                reason="time_exit",
                position_id=pos.id,
                token=pos.token,
                symbol=pos.symbol,
                token_amount=amount,
                age_hours=age_hours,
                error=result.reason,
                tx_hash=result.tx_hash,
                pending_sigs=result.pending_sigs or None,
                retry_in_seconds=delay,
                sol_out_lamports=result.sol_out_lamports or None,
                value_sol=lamports_to_sol(result.sol_out_lamports) if result.sol_out_lamports else None,
            )
            return True

        self._clear_sell_backoff(pos)
        new_bal = await self._apply_post_sell_balance(
            pos, sold_amount=amount, full_exit=True
        )
        exec_pnl = self._exec_pnl_pct(pos, int(result.sol_out_lamports or 0))
        self._log(
            "sell",
            reason="time_exit",
            position_id=pos.id,
            token=pos.token,
            symbol=pos.symbol,
            token_amount=amount,
            remaining_tokens=new_bal,
            age_hours=age_hours,
            closed=pos.closed,
            tx_hash=result.tx_hash,
            route=result.route or pos.route_kind,
            sol_out_lamports=result.sol_out_lamports,
            value_sol=lamports_to_sol(result.sol_out_lamports),
            value_estimated=result.value_estimated,
            exec_pnl_pct=exec_pnl,
            wallet_cost_lamports=pos.wallet_cost_lamports or None,
            sol_in_lamports=pos.sol_in_lamports or None,
        )
        logger.info(
            "Time-exit sold %s tx=%s remaining=%s closed=%s exec_pnl=%s",
            pos.symbol or pos.token,
            result.tx_hash,
            pos.remaining_amount,
            pos.closed,
            f"{exec_pnl:.2f}%" if exec_pnl is not None else "n/a",
        )
        return True

    async def _maybe_exit(
        self, pos: Position, pnl_pct: float, *, mark_source: str = ""
    ) -> None:
        # Profit protection first — this is what stops early-green → hard SL.
        if await self._maybe_giveback_exit(pos, pnl_pct, mark_source=mark_source):
            return
        if await self._maybe_trail_exit(pos, pnl_pct, mark_source=mark_source):
            return
        await self._fire_levels(pos, pnl_pct, kind="sl", mark_source=mark_source)
        if pos.closed:
            return
        await self._fire_levels(pos, pnl_pct, kind="tp", mark_source=mark_source)

    def _trail_hit(self, pos: Position, pnl_pct: float) -> str | None:
        trail = self.cfg.trail
        if not trail.enabled:
            return None
        peak = float(pos.peak_pnl_pct or 0.0)
        if peak < trail.arm_pct:
            return None
        if pnl_pct <= trail.lock_pct:
            return "lock"
        if pnl_pct <= peak - trail.drawdown_pct:
            return "drawdown"
        return None

    def _giveback_hit(self, pos: Position, pnl_pct: float) -> bool:
        gb = self.cfg.giveback
        if not gb.enabled:
            return False
        peak = float(pos.peak_pnl_pct or 0.0)
        if peak < gb.min_peak_pct:
            return False
        age_s = time.time() - pos.opened_at
        if age_s < gb.min_age_seconds:
            return False
        return pnl_pct < gb.exit_below_pct

    async def _maybe_trail_exit(
        self, pos: Position, pnl_pct: float, *, mark_source: str = ""
    ) -> bool:
        reason = self._trail_hit(pos, pnl_pct)
        if not reason:
            return False
        peak = float(pos.peak_pnl_pct or 0.0)
        logger.info(
            "Exit TRAIL(%s) %s pnl=%.2f%% peak=%.2f%% lock=%.1f drawdown=%.1f source=%s",
            reason,
            pos.symbol or pos.token,
            pnl_pct,
            peak,
            self.cfg.trail.lock_pct,
            self.cfg.trail.drawdown_pct,
            mark_source or "-",
        )
        return await self._sell_all(
            pos,
            reason=f"trail_{reason}",
            pnl_pct=pnl_pct,
            level_pct=peak,
            mark_source=mark_source,
        )

    async def _maybe_giveback_exit(
        self, pos: Position, pnl_pct: float, *, mark_source: str = ""
    ) -> bool:
        if not self._giveback_hit(pos, pnl_pct):
            return False
        peak = float(pos.peak_pnl_pct or 0.0)
        age_s = time.time() - pos.opened_at
        logger.info(
            "Exit GIVEBACK %s pnl=%.2f%% peak=%.2f%% age=%.0fs source=%s (failed breakout)",
            pos.symbol or pos.token,
            pnl_pct,
            peak,
            age_s,
            mark_source or "-",
        )
        return await self._sell_all(
            pos,
            reason="giveback",
            pnl_pct=pnl_pct,
            level_pct=peak,
            mark_source=mark_source,
        )

    async def _sell_all(
        self,
        pos: Position,
        *,
        reason: str,
        pnl_pct: float,
        level_pct: float | None = None,
        mark_source: str = "",
    ) -> bool:
        """Full remainder sell with shared backoff / logging. True if attempt made."""
        now = time.time()
        if pos.next_sell_at > now:
            logger.debug(
                "Exit %s %s delayed %.1fs (streak=%s)",
                reason.upper(),
                pos.symbol or pos.token,
                pos.next_sell_at - now,
                pos.sell_fail_streak,
            )
            return True

        bal_probe = await self._probe_token_balance(pos)
        if not bal_probe.ok:
            return True  # attempt deferred — cannot size sell safely
        bal = bal_probe.balance
        async with self._lock:
            pos.remaining_amount = bal
            if bal > 0:
                pos.empty_balance_streak = 0
        if bal <= 0:
            await self._maybe_close_if_empty(pos, reason=f"{reason}_balance_zero")
            return True

        result = await self.trader.sell(pos.token, bal, pos.route())
        if not result.ok:
            delay = self._note_sell_failure(pos)
            logger.error(
                "Sell failed for %s (%s): %s (retry in %.1fs)",
                pos.token,
                reason,
                result.reason,
                delay,
            )
            self._log(
                "sell_failed",
                reason=reason,
                position_id=pos.id,
                token=pos.token,
                symbol=pos.symbol,
                pnl_pct=pnl_pct,
                peak_pnl_pct=pos.peak_pnl_pct,
                level_pct=level_pct,
                token_amount=bal,
                error=result.reason,
                tx_hash=result.tx_hash,
                pending_sigs=result.pending_sigs or None,
                retry_in_seconds=delay,
                sol_out_lamports=result.sol_out_lamports or None,
                value_sol=lamports_to_sol(result.sol_out_lamports) if result.sol_out_lamports else None,
                mark_source=mark_source or None,
            )
            return True

        self._clear_sell_backoff(pos)
        new_bal = await self._apply_post_sell_balance(
            pos, sold_amount=bal, full_exit=True
        )
        exec_pnl = self._exec_pnl_pct(pos, int(result.sol_out_lamports or 0))
        self._log(
            "sell",
            reason=reason,
            position_id=pos.id,
            token=pos.token,
            symbol=pos.symbol,
            pnl_pct=pnl_pct,
            mark_pnl_pct=pnl_pct,
            peak_pnl_pct=pos.peak_pnl_pct,
            exec_pnl_pct=exec_pnl,
            level_pct=level_pct,
            sell_remainder_pct=100,
            token_amount=bal,
            remaining_tokens=new_bal,
            closed=pos.closed,
            tx_hash=result.tx_hash,
            route=result.route or pos.route_kind,
            sol_out_lamports=result.sol_out_lamports,
            value_sol=lamports_to_sol(result.sol_out_lamports),
            value_estimated=result.value_estimated,
            wallet_cost_lamports=pos.wallet_cost_lamports or None,
            sol_in_lamports=pos.sol_in_lamports or None,
            mark_source=mark_source or None,
        )
        logger.info(
            "Sold %s reason=%s tx=%s remaining=%s closed=%s mark_pnl=%.2f%% peak=%.2f%% exec_pnl=%s source=%s",
            pos.symbol or pos.token,
            reason,
            result.tx_hash,
            pos.remaining_amount,
            pos.closed,
            pnl_pct,
            pos.peak_pnl_pct,
            f"{exec_pnl:.2f}%" if exec_pnl is not None else "n/a",
            mark_source or "-",
        )
        return True

    async def _fire_levels(
        self, pos: Position, pnl_pct: float, kind: str, *, mark_source: str = ""
    ) -> None:
        levels: list[ExitLevel]
        fired: list[bool]
        if kind == "tp":
            levels = self.cfg.take_profit
            fired = pos.tp_fired
            hit = lambda lvl: pnl_pct >= lvl.pct
        else:
            levels = self.cfg.stop_loss
            fired = pos.sl_fired
            hit = lambda lvl: pnl_pct <= -lvl.pct

        while len(fired) < len(levels):
            fired.append(False)

        for i, level in enumerate(levels):
            if fired[i]:
                continue
            if not hit(level):
                continue

            # Backoff after failures — still retries forever, just not every 0.75s.
            now = time.time()
            if pos.next_sell_at > now:
                logger.debug(
                    "Exit %s %s delayed %.1fs (streak=%s)",
                    kind.upper(),
                    pos.symbol or pos.token,
                    pos.next_sell_at - now,
                    pos.sell_fail_streak,
                )
                return

            bal_probe = await self._probe_token_balance(pos)
            if not bal_probe.ok:
                return  # cannot size sell
            bal = bal_probe.balance
            async with self._lock:
                pos.remaining_amount = bal
                if bal > 0:
                    pos.empty_balance_streak = 0
            if bal <= 0:
                await self._maybe_close_if_empty(pos, reason=f"{kind}_balance_zero")
                return

            sell_amount = int(bal * (level.sell_remainder_pct / 100.0))
            if level.sell_remainder_pct >= 100:
                sell_amount = bal
            if sell_amount <= 0:
                fired[i] = True
                continue

            logger.info(
                "Exit %s %s pnl=%.2f%% sell=%s/%s (%.0f%% of remainder) source=%s",
                kind.upper(),
                pos.symbol or pos.token,
                pnl_pct,
                sell_amount,
                bal,
                level.sell_remainder_pct,
                mark_source or "-",
            )
            result = await self.trader.sell(pos.token, sell_amount, pos.route())
            if not result.ok:
                delay = self._note_sell_failure(pos)
                logger.error(
                    "Sell failed for %s: %s (retry in %.1fs)",
                    pos.token,
                    result.reason,
                    delay,
                )
                self._log(
                    "sell_failed",
                    reason=kind,
                    position_id=pos.id,
                    token=pos.token,
                    symbol=pos.symbol,
                    pnl_pct=pnl_pct,
                    level_pct=level.pct,
                    sell_remainder_pct=level.sell_remainder_pct,
                    token_amount=sell_amount,
                    error=result.reason,
                    tx_hash=result.tx_hash,
                    pending_sigs=result.pending_sigs or None,
                    retry_in_seconds=delay,
                    sol_out_lamports=result.sol_out_lamports or None,
                    value_sol=lamports_to_sol(result.sol_out_lamports) if result.sol_out_lamports else None,
                    mark_source=mark_source or None,
                )
                # Do not mark fired — retry after backoff.
                return
            fired[i] = True
            self._clear_sell_backoff(pos)
            new_bal = await self._apply_post_sell_balance(
                pos,
                sold_amount=sell_amount,
                full_exit=level.sell_remainder_pct >= 100,
            )
            exec_pnl = self._exec_pnl_pct(pos, int(result.sol_out_lamports or 0))
            self._log(
                "sell",
                reason=kind,
                position_id=pos.id,
                token=pos.token,
                symbol=pos.symbol,
                pnl_pct=pnl_pct,
                mark_pnl_pct=pnl_pct,
                peak_pnl_pct=pos.peak_pnl_pct,
                exec_pnl_pct=exec_pnl,
                level_pct=level.pct,
                sell_remainder_pct=level.sell_remainder_pct,
                token_amount=sell_amount,
                remaining_tokens=new_bal,
                closed=pos.closed,
                tx_hash=result.tx_hash,
                route=result.route or pos.route_kind,
                sol_out_lamports=result.sol_out_lamports,
                value_sol=lamports_to_sol(result.sol_out_lamports),
                value_estimated=result.value_estimated,
                wallet_cost_lamports=pos.wallet_cost_lamports or None,
                sol_in_lamports=pos.sol_in_lamports or None,
                mark_source=mark_source or None,
            )
            logger.info(
                "Sold %s tx=%s remaining=%s closed=%s mark_pnl=%.2f%% exec_pnl=%s source=%s",
                pos.symbol or pos.token,
                result.tx_hash,
                pos.remaining_amount,
                pos.closed,
                pnl_pct,
                f"{exec_pnl:.2f}%" if exec_pnl is not None else "n/a",
                mark_source or "-",
            )
            if pos.closed:
                return
