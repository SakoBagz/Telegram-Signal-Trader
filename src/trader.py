from __future__ import annotations

import asyncio
import base64
import json
import logging
import ssl
import time
from dataclasses import dataclass, field

import aiohttp
import certifi

from .config import LAMPORTS_PER_SOL, WSOL_MINT, AppConfig
from .pump_curve import (
    DEFAULT_FEE_BPS,
    bonding_curve_pda,
    parse_bonding_curve,
    sell_sol_lamports,
)
from .solana_client import BalanceReadError, SolanaClient, lamports_to_sol
from .verifier import RouteInfo, find_route

logger = logging.getLogger(__name__)


@dataclass
class TradeResult:
    ok: bool
    token: str
    route: str = ""
    fee: int | None = None
    pair_or_pool: str = ""
    sol_in_lamports: int = 0
    sol_out_lamports: int = 0
    token_amount: int = 0
    entry_price_lamports_per_token: float = 0.0
    tx_hash: str = ""
    reason: str = ""
    value_estimated: bool = False
    # Wallet SOL drained by the successful buy tx (fees/tips/rent included). Logging only.
    wallet_cost_lamports: int = 0
    # Prior sigs submitted during this sell that timed out (may still land later).
    pending_sigs: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class MarkQuote:
    """Sellable-price mark for TP/SL (lamports SOL per raw token unit)."""

    price_lamports_per_token: float
    sol_out_lamports: int
    amount: int
    source: str  # bonding_curve | jupiter | jupiter_cache | dexscreener | none
    phase: str  # curve | migrated | unknown
    from_cache: bool = False


def is_retryable_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    needles = (
        "slippage",
        "insufficient",
        "0x1771",
        "custom program error",
        "blockhash",
        "timeout",
        "expired",
        "too little",
        "failed to land",
        "priority",
        "rate limit",
        "429",
        "503",
        "simulate",
    )
    return any(n in msg for n in needles)


class Trader:
    def __init__(self, cfg: AppConfig, client: SolanaClient):
        self.cfg = cfg
        self.client = client
        self._http: aiohttp.ClientSession | None = None
        # mint -> "curve" | "migrated" (once migrated, sticky)
        self._phase_cache: dict[str, str] = {}
        # (mint, amount) -> (monotonic_ts, sol_out, price)
        self._jup_mark_cache: dict[tuple[str, int], tuple[float, int, float]] = {}

    async def _session(self) -> aiohttp.ClientSession:
        if self._http is None or self._http.closed:
            # macOS Python often lacks system CA roots; certifi fixes PumpPortal SSL.
            ssl_ctx = ssl.create_default_context(cafile=certifi.where())
            connector = aiohttp.TCPConnector(ssl=ssl_ctx)
            self._http = aiohttp.ClientSession(connector=connector)
        return self._http

    async def close(self) -> None:
        if self._http and not self._http.closed:
            await self._http.close()

    def buy_budget_lamports(self, balance: int) -> int:
        spend = int(balance * self.cfg.sol_spend_pct)
        reserve = max(self.cfg.sol_reserve_lamports, 0)
        max_spend = max(balance - reserve, 0)
        return min(spend, max_spend)

    async def buy(self, token: str, route: RouteInfo | None = None) -> TradeResult:
        # Prefer PumpPortal; find_route no longer does a full trade-local probe.
        # Jupiter is sequential fallback below — never raced on the happy path.
        route = route or await find_route(self.client, token, self.cfg)
        if route is None:
            return TradeResult(ok=False, token=token, reason="no_route")

        balance = await self.client.sol_balance()
        sol_in = self.buy_budget_lamports(balance)
        if sol_in <= 0:
            return TradeResult(ok=False, token=token, reason="insufficient_sol")

        # Skip pre-buy token balance RPC for fresh pump buys when configured.
        # Retries always re-read baseline so prior fills are not attributed to a new tx.
        assume_zero = (
            self.cfg.assume_zero_token_balance_on_pump_buy and token.endswith("pump")
        )
        slips = self.cfg.slippage_ladder()
        last_err = ""
        saw_route_error = False
        pending_sigs: list[str] = []
        # Absolute baseline at buy() start — used only for orphan-bag recovery logging.
        start_bal = 0
        if not self.cfg.dry_run and not assume_zero:
            try:
                start_bal = await self.client.token_balance(token)
            except BalanceReadError as exc:
                logger.warning("pre-buy balance read failed (continuing): %s", exc)

        for idx, slip in enumerate(slips):
            priority = self.cfg.priority_fee_for_attempt(idx)
            try:
                # Prefer PumpPortal; fall back to Jupiter within each attempt (sequential).
                order = ["pumpportal", "jupiter"]
                if route.kind == "jupiter":
                    order = ["jupiter", "pumpportal"]

                # Recover if a prior timed-out sig actually landed before sending another buy.
                if pending_sigs and not self.cfg.dry_run:
                    recovered = await self._recover_landed_buy(
                        token,
                        pending_sigs,
                        start_bal if not assume_zero else 0,
                        sol_in=sol_in,
                    )
                    if recovered is not None:
                        return recovered

                # Per-attempt baseline: only assume_zero on the first attempt.
                if self.cfg.dry_run:
                    bal_before = 0
                elif assume_zero and idx == 0 and not pending_sigs:
                    bal_before = 0
                else:
                    try:
                        bal_before = await self.client.token_balance(token)
                    except BalanceReadError as exc:
                        last_err = f"balance_read_failed:{exc}"
                        logger.warning(
                            "buy baseline balance failed slip=%s: %s", slip, exc
                        )
                        if idx + 1 < len(slips):
                            continue
                        break

                tx_hash = ""
                used = route.kind
                sol_before = 0 if self.cfg.dry_run else await self.client.sol_balance(use_cache=False)
                for kind in order:
                    try:
                        tx_hash = await self._buy_once(
                            token, kind, sol_in, slip, priority_fee_sol=priority
                        )
                        used = kind
                        logger.info("buy route=%s mint=%s slip=%s", used, token, slip)
                        break
                    except Exception as inner:
                        last_err = str(inner)
                        saw_route_error = True
                        logger.warning(
                            "buy %s via %s slip=%s failed: %s", token, kind, slip, inner
                        )
                        continue
                else:
                    if is_retryable_error(Exception(last_err)) and idx + 1 < len(slips):
                        continue
                    break

                if self.cfg.dry_run:
                    # Estimate fill via Jupiter quote when possible.
                    token_out = await self._jupiter_quote_out(WSOL_MINT, token, sol_in, slip)
                    entry = (sol_in / token_out) if token_out else 0.0
                    return TradeResult(
                        ok=True,
                        token=token,
                        route=used,
                        sol_in_lamports=sol_in,
                        token_amount=token_out or 1,
                        entry_price_lamports_per_token=entry,
                        tx_hash=tx_hash,
                        reason="dry_run",
                    )

                filled = await self._await_buy_fill(
                    token, tx_hash, bal_before, sol_before
                )
                if filled is None:
                    last_err = f"confirm_timeout:{tx_hash}"
                    pending_sigs.append(tx_hash)
                    # One recovery pass for this sig before retrying.
                    recovered = await self._recover_landed_buy(
                        token, [tx_hash], bal_before, sol_in=sol_in
                    )
                    if recovered is not None:
                        return recovered
                    if idx + 1 < len(slips):
                        continue
                    # Final recovery across all pending before giving up.
                    recovered = await self._recover_landed_buy(
                        token,
                        pending_sigs,
                        start_bal if not assume_zero else 0,
                        sol_in=sol_in,
                    )
                    if recovered is not None:
                        return recovered
                    return TradeResult(
                        ok=False,
                        token=token,
                        reason=last_err,
                        tx_hash=tx_hash,
                        route=used,
                        pending_sigs=list(pending_sigs),
                    )

                token_amount, wallet_cost = filled
                return self._buy_result(
                    token=token,
                    used=used,
                    sol_in=sol_in,
                    token_amount=token_amount,
                    tx_hash=tx_hash,
                    wallet_cost=wallet_cost,
                )
            except RuntimeError as exc:
                last_err = str(exc)
                logger.warning("buy attempt slip=%s failed: %s", slip, exc)
                # Failed tx must not claim leftover tokens from an earlier fill.
                if last_err.startswith("tx_failed:"):
                    # Extract sig if present and skip attribution.
                    if ":" in last_err:
                        parts = last_err.split(":")
                        if len(parts) >= 2 and parts[1]:
                            # tx_failed:<sig>:...
                            pass
                    if idx + 1 < len(slips):
                        continue
                    # Before hard-fail, recover any earlier pending fill.
                    recovered = await self._recover_landed_buy(
                        token,
                        pending_sigs,
                        start_bal if not assume_zero else 0,
                        sol_in=sol_in,
                    )
                    if recovered is not None:
                        return recovered
                    break
                if is_retryable_error(exc) and idx + 1 < len(slips):
                    continue
                break
            except Exception as exc:
                last_err = str(exc)
                logger.warning("buy attempt slip=%s failed: %s", slip, exc)
                if is_retryable_error(exc) and idx + 1 < len(slips):
                    continue
                break

        recovered = await self._recover_landed_buy(
            token,
            pending_sigs,
            start_bal if not assume_zero else 0,
            sol_in=sol_in,
        )
        if recovered is not None:
            return recovered

        reason = last_err or "buy_failed"
        if saw_route_error and (
            "pumpportal" in reason.lower()
            or "jupiter" in reason.lower()
            or "no_route" in reason.lower()
        ):
            # Both venues failed to build/quote — surface as no_route for logs.
            if "no_route" not in reason.lower():
                reason = f"no_route:{reason}"
        return TradeResult(
            ok=False,
            token=token,
            reason=reason,
            route=route.kind,
            pending_sigs=list(pending_sigs),
        )

    def _buy_result(
        self,
        *,
        token: str,
        used: str,
        sol_in: int,
        token_amount: int,
        tx_hash: str,
        wallet_cost: int,
        reason: str = "",
    ) -> TradeResult:
        if (
            self.cfg.mark_entry_use_wallet_cost
            and wallet_cost > 0
            and token_amount > 0
        ):
            entry = wallet_cost / token_amount
        else:
            entry = (sol_in / token_amount) if token_amount else 0.0
        return TradeResult(
            ok=True,
            token=token,
            route=used,
            sol_in_lamports=sol_in,
            token_amount=token_amount,
            entry_price_lamports_per_token=entry,
            tx_hash=tx_hash,
            wallet_cost_lamports=wallet_cost,
            reason=reason,
        )

    async def _recover_landed_buy(
        self,
        token: str,
        pending_sigs: list[str],
        bal_before: int,
        *,
        sol_in: int = 0,
    ) -> TradeResult | None:
        """If a timed-out buy sig actually confirmed with a token delta, treat as fill."""
        if self.cfg.dry_run or not pending_sigs:
            return None
        try:
            bal_after = await self.client.token_balance(token)
        except BalanceReadError as exc:
            logger.warning("recover buy balance failed: %s", exc)
            return None
        delta = max(int(bal_after) - int(bal_before), 0)
        if delta <= 0:
            return None
        winning = ""
        for sig in reversed(pending_sigs):
            status = await self.client.signature_status(sig)
            if status == "ok":
                winning = sig
                break
        if not winning:
            # Tokens appeared but no pending sig confirmed — do not guess attribution.
            logger.warning(
                "buy recovery: wallet has +%s tokens but no pending sig confirmed ok "
                "(sigs=%s) — not attributing",
                delta,
                [s[:16] for s in pending_sigs],
            )
            return None
        logger.info(
            "Recovered landed buy for %s delta=%s via %s",
            token[:8],
            delta,
            winning[:16],
        )
        return self._buy_result(
            token=token,
            used="recovered",
            sol_in=sol_in,
            token_amount=delta,
            tx_hash=winning,
            wallet_cost=0,
            reason="recovered_pending_sig",
        )

    async def _await_buy_fill(
        self,
        token: str,
        tx_hash: str,
        bal_before: int,
        sol_before: int,
    ) -> tuple[int, int] | None:
        """Confirm fill for *this* signature only.

        Token delta without an OK signature status is never treated as this tx's fill
        (avoids attributing leftover inventory from an earlier attempt to a failed retry).
        Propagates tx_failed RuntimeError when the signature errs.

        Status/confirm can poll fast; token_balance is throttled separately so we do not
        stampede Helius (mint owner + token accounts) every confirm tick.
        """
        timeout = float(self.cfg.confirm_timeout_seconds)
        interval = max(float(self.cfg.confirm_poll_interval), 0.05)
        # Balance reads are multi-RPC; keep them slower than status polls by default.
        bal_interval = max(
            float(getattr(self.cfg, "buy_balance_poll_interval", 0.4) or 0.4),
            interval,
        )

        confirm_task = asyncio.create_task(
            self.client.confirm_signature(tx_hash, timeout=timeout),
            name="buy_confirm",
        )
        token_amount = 0
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        next_bal_at = loop.time()  # probe immediately once

        async def _wallet_cost() -> int:
            sol_after = await self.client.sol_balance(use_cache=False)
            return max(int(sol_before) - int(sol_after), 0)

        try:
            while loop.time() < deadline:
                # Balance can land before RPC marks the sig confirmed — only claim
                # once this signature is OK (not merely because wallet already holds).
                now = loop.time()
                if now >= next_bal_at:
                    next_bal_at = now + bal_interval
                    try:
                        bal_after = await self.client.token_balance(token)
                        delta = max(int(bal_after) - int(bal_before), 0)
                        if delta > 0:
                            status = await self.client.signature_status(tx_hash)
                            if status == "ok":
                                confirm_task.cancel()
                                await asyncio.gather(confirm_task, return_exceptions=True)
                                token_amount = delta
                                wallet_cost = await _wallet_cost()
                                logger.info(
                                    "buy fill via balance+sig mint=%s amount=%s sig=%s",
                                    token[:8],
                                    token_amount,
                                    tx_hash[:16],
                                )
                                return token_amount, wallet_cost
                            if status == "err":
                                confirm_task.cancel()
                                await asyncio.gather(confirm_task, return_exceptions=True)
                                logger.warning(
                                    "buy sig %s erred with leftover delta=%s — "
                                    "not attributing to this tx",
                                    tx_hash[:16],
                                    delta,
                                )
                                raise RuntimeError(f"tx_failed:{tx_hash}:balance_delta_ignored")
                            # pending/unknown: keep waiting for confirm task
                    except BalanceReadError as exc:
                        logger.warning("buy balance poll failed (not treating as fill): %s", exc)
                    except RuntimeError:
                        raise
                    except Exception as exc:
                        logger.debug("buy balance poll failed: %s", exc)

                if confirm_task.done():
                    break
                # Sleep in short confirm ticks; balance only fires when next_bal_at elapses.
                sleep_for = min(interval, max(next_bal_at - loop.time(), 0.01))
                await asyncio.sleep(sleep_for)

            # Drain confirm task
            try:
                confirmed = await confirm_task
            except asyncio.CancelledError:
                confirmed = False
            except RuntimeError:
                raise
            except Exception as exc:
                logger.debug("buy confirm task ended: %s", exc)
                confirmed = False

            if not confirmed:
                # Timeout — do not claim on leftover tokens alone.
                status = await self.client.signature_status(tx_hash)
                if status == "ok":
                    confirmed = True
                else:
                    return None

            # Confirmed OK — read delta (with brief lag allowance).
            try:
                bal_after = await self.client.token_balance(token)
                token_amount = max(int(bal_after) - int(bal_before), 0)
            except BalanceReadError as exc:
                logger.warning("buy post-confirm balance failed: %s", exc)
                token_amount = 0
            if token_amount <= 0:
                await asyncio.sleep(0.4)
                try:
                    bal_after = await self.client.token_balance(token)
                    token_amount = max(int(bal_after) - int(bal_before), 0)
                except BalanceReadError:
                    token_amount = 0

            if token_amount <= 0:
                return None
            wallet_cost = await _wallet_cost()
            return token_amount, wallet_cost
        finally:
            if not confirm_task.done():
                confirm_task.cancel()
                await asyncio.gather(confirm_task, return_exceptions=True)

    async def _buy_once(
        self,
        token: str,
        kind: str,
        sol_in_lamports: int,
        slippage_bps: int,
        priority_fee_sol: float,
    ) -> str:
        if kind == "pumpportal":
            return await self._pumpportal_trade(
                action="buy",
                mint=token,
                amount=sol_in_lamports / LAMPORTS_PER_SOL,
                denominated_in_sol=True,
                slippage_bps=slippage_bps,
                priority_fee_sol=priority_fee_sol,
            )
        return await self._jupiter_swap(
            input_mint=WSOL_MINT,
            output_mint=token,
            amount=sol_in_lamports,
            slippage_bps=slippage_bps,
            priority_fee_sol=priority_fee_sol,
        )

    async def sell(self, token: str, amount: int, route: RouteInfo) -> TradeResult:
        if amount <= 0:
            return TradeResult(ok=False, token=token, reason="zero_amount")

        if not self.cfg.dry_run:
            try:
                bal = await self.client.token_balance(token)
            except BalanceReadError as exc:
                logger.warning("sell pre-balance failed (not treating as empty): %s", exc)
                return TradeResult(ok=False, token=token, reason=f"balance_read_failed:{exc}")
            amount = min(amount, bal)
            if amount <= 0:
                return TradeResult(ok=False, token=token, reason="no_balance")
        else:
            # Dry-run exits must not depend on wallet token balance or live sell builds.
            # Prefer a venue dry-run probe, but always close with mark-price estimate.
            used = route.kind or "pumpportal"
            for kind in ([route.kind] if route.kind else []) + ["pumpportal", "jupiter"]:
                if not kind:
                    continue
                try:
                    tx_hash = await self._sell_once(
                        token,
                        kind,
                        amount,
                        self.cfg.slippage_bps,
                        priority_fee_sol=self.cfg.priority_fee_sol,
                    )
                    used = kind
                    sol_out = await self._jupiter_quote_out(
                        token, WSOL_MINT, amount, self.cfg.slippage_bps
                    )
                    if sol_out <= 0:
                        mark = await self.price_lamports_per_token(token, amount)
                        sol_out = int(mark * amount) if mark > 0 else 0
                    return TradeResult(
                        ok=True,
                        token=token,
                        route=used,
                        token_amount=amount,
                        sol_out_lamports=sol_out,
                        tx_hash=tx_hash,
                        reason="dry_run",
                        value_estimated=True,
                    )
                except Exception as exc:
                    logger.debug("dry_run sell probe via %s failed: %s", kind, exc)
                    continue
            mark = await self.price_lamports_per_token(token, amount)
            sol_out = int(mark * amount) if mark > 0 else 0
            return TradeResult(
                ok=True,
                token=token,
                route=used,
                token_amount=amount,
                sol_out_lamports=sol_out,
                tx_hash=f"dry_run_mark_{used}",
                reason="dry_run",
                value_estimated=True,
            )

        slips = self.cfg.slippage_ladder()
        last_err = ""
        pending_sigs: list[str] = []
        tokens_before = amount
        for idx, slip in enumerate(slips):
            priority = self.cfg.priority_fee_for_attempt(idx)
            try:
                order = ["pumpportal", "jupiter"]
                if route.kind == "jupiter":
                    order = ["jupiter", "pumpportal"]

                # If a prior timed-out sig actually landed, don't double-sell.
                landed = await self._recover_landed_sell(token, tokens_before, pending_sigs)
                if landed is not None:
                    return landed

                sol_before = await self.client.sol_balance(use_cache=False)
                tx_hash = ""
                used = route.kind
                for kind in order:
                    try:
                        tx_hash = await self._sell_once(
                            token, kind, amount, slip, priority_fee_sol=priority
                        )
                        used = kind
                        break
                    except Exception as inner:
                        last_err = str(inner)
                        logger.warning(
                            "sell %s via %s slip=%s failed: %s", token, kind, slip, inner
                        )
                        continue
                else:
                    if is_retryable_error(Exception(last_err)) and idx + 1 < len(slips):
                        continue
                    break

                confirmed = await self.client.confirm_signature(tx_hash)
                if not confirmed:
                    last_err = f"confirm_timeout:{tx_hash}"
                    pending_sigs.append(tx_hash)
                    logger.info(
                        "Sell sig %s timed out — replacing with higher tip/slip (pending=%s)",
                        tx_hash[:16],
                        len(pending_sigs),
                    )
                    # Immediate replace: next ladder step (higher tip/slip), do not wait
                    # for another monitor tick.
                    if idx + 1 < len(slips):
                        continue
                    # Last attempt timed out — one more recovery check.
                    landed = await self._recover_landed_sell(token, tokens_before, pending_sigs)
                    if landed is not None:
                        return landed
                    return TradeResult(
                        ok=False,
                        token=token,
                        reason=last_err,
                        tx_hash=tx_hash,
                        route=used,
                        pending_sigs=list(pending_sigs),
                    )

                sol_after = await self.client.sol_balance(use_cache=False)
                sol_out = max(int(sol_after) - int(sol_before), 0)
                estimated = False
                if sol_out == 0:
                    # Balance can lag; fall back to executable mark for the sold size.
                    mark = await self.executable_mark(token, amount, urgent=True)
                    sol_out = int(mark.sol_out_lamports or 0)
                    estimated = True
                return TradeResult(
                    ok=True,
                    token=token,
                    route=used,
                    token_amount=amount,
                    sol_out_lamports=sol_out,
                    tx_hash=tx_hash,
                    value_estimated=estimated,
                    pending_sigs=list(pending_sigs),
                )
            except RuntimeError as exc:
                last_err = str(exc)
                logger.warning("sell attempt slip=%s failed: %s", slip, exc)
                if last_err.startswith("tx_failed:") and idx + 1 < len(slips):
                    continue
                if is_retryable_error(exc) and idx + 1 < len(slips):
                    continue
                break
            except Exception as exc:
                last_err = str(exc)
                logger.warning("sell attempt slip=%s failed: %s", slip, exc)
                if is_retryable_error(exc) and idx + 1 < len(slips):
                    continue
                break

        landed = await self._recover_landed_sell(token, tokens_before, pending_sigs)
        if landed is not None:
            return landed
        return TradeResult(
            ok=False,
            token=token,
            reason=last_err or "sell_failed",
            pending_sigs=list(pending_sigs),
        )

    async def _recover_landed_sell(
        self, token: str, tokens_before: int, pending_sigs: list[str]
    ) -> TradeResult | None:
        """If a timed-out sell actually landed (or bag is gone), treat as success."""
        if self.cfg.dry_run:
            return None
        try:
            bal = await self.client.token_balance(token)
        except BalanceReadError as exc:
            logger.warning("recover sell balance failed: %s", exc)
            return None
        if bal >= tokens_before:
            # Still holding — check if any pending sig finalized successfully anyway.
            for sig in reversed(pending_sigs):
                status = await self.client.signature_status(sig)
                if status == "ok":
                    # Tokens somehow unchanged but tx ok — unusual; still not a fill.
                    break
            return None

        sold = max(tokens_before - bal, 0)
        winning_sig = ""
        for sig in reversed(pending_sigs):
            status = await self.client.signature_status(sig)
            if status == "ok":
                winning_sig = sig
                break
        if not winning_sig and pending_sigs:
            winning_sig = pending_sigs[-1]
        sold_amt = sold or tokens_before
        sol_out = 0
        try:
            mark = await self.executable_mark(token, sold_amt, urgent=True)
            sol_out = int(mark.sol_out_lamports or 0)
        except Exception as exc:
            # TODO: parse pre/post SOL from getTransaction for exact recovered fills.
            logger.debug("recovered sell mark estimate failed: %s", exc)
        logger.info(
            "Recovered landed sell for %s bal %s→%s via %s sol_out~%s",
            token,
            tokens_before,
            bal,
            winning_sig[:16] if winning_sig else "-",
            sol_out,
        )
        return TradeResult(
            ok=True,
            token=token,
            route="recovered",
            token_amount=sold_amt,
            sol_out_lamports=sol_out,
            tx_hash=winning_sig,
            value_estimated=True,
            reason="recovered_pending_sig",
            pending_sigs=list(pending_sigs),
        )

    async def _sell_once(
        self,
        token: str,
        kind: str,
        amount: int,
        slippage_bps: int,
        priority_fee_sol: float,
    ) -> str:
        if kind == "pumpportal":
            # PumpPortal sell amounts must be UI tokens or "N%", NOT raw base units.
            # Evidence: raw ints → HTTP 400; "100%" / UI floats → 200 + tx bytes.
            decimals = await self.client.mint_decimals(token)
            if decimals is None:
                decimals = 6
            wallet_bal = amount
            if not self.cfg.dry_run:
                try:
                    wallet_bal = await self.client.token_balance(token)
                except BalanceReadError as exc:
                    logger.warning(
                        "sell_once balance failed — using requested amount only: %s", exc
                    )
                    wallet_bal = amount
            if wallet_bal > 0 and amount >= wallet_bal:
                pp_amount: float | int | str = "100%"
            else:
                pp_amount = amount / (10 ** int(decimals))
            return await self._pumpportal_trade(
                action="sell",
                mint=token,
                amount=pp_amount,
                denominated_in_sol=False,
                slippage_bps=slippage_bps,
                priority_fee_sol=priority_fee_sol,
            )
        return await self._jupiter_swap(
            input_mint=token,
            output_mint=WSOL_MINT,
            amount=amount,
            slippage_bps=slippage_bps,
            priority_fee_sol=priority_fee_sol,
        )

    async def _pumpportal_trade(
        self,
        action: str,
        mint: str,
        amount: float | int,
        denominated_in_sol: bool,
        slippage_bps: int,
        priority_fee_sol: float,
    ) -> str:
        slippage_pct = max(int(round(slippage_bps / 100)), 1)
        body = {
            "publicKey": self.client.address,
            "action": action,
            "mint": mint,
            "amount": amount,
            "denominatedInSol": "true" if denominated_in_sol else "false",
            "slippage": slippage_pct,
            "priorityFee": priority_fee_sol,
            "pool": "auto",
        }
        session = await self._session()
        async with session.post(self.cfg.pumpportal_trade_local, json=body, timeout=20) as resp:
            raw = await resp.read()
            if resp.status != 200:
                raise RuntimeError(f"pumpportal_http_{resp.status}:{raw[:300]!r}")
            if raw[:1] == b"{":
                err = json.loads(raw)
                raise RuntimeError(f"pumpportal_error:{err}")
            if self.cfg.dry_run:
                # One trade-local build validates the route; do not sign/send.
                logger.info(
                    "[dry_run] PumpPortal %s mint=%s amount=%s slip=%s%% tip=%s",
                    action,
                    mint,
                    amount,
                    slippage_pct,
                    priority_fee_sol,
                )
                return f"dry_run_pumpportal_{action}"
            signed = self.client.sign_versioned_tx_bytes(raw)
            return await self.client.send_versioned_tx(signed)

    async def _jupiter_quote(
        self, input_mint: str, output_mint: str, amount: int, slippage_bps: int
    ) -> dict:
        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount),
            "slippageBps": str(slippage_bps),
        }
        session = await self._session()
        async with session.get(self.cfg.jupiter_quote, params=params, timeout=12) as resp:
            raw = await resp.read()
            if not raw:
                raise RuntimeError(f"jupiter_quote_empty_body status={resp.status}")
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"jupiter_quote_non_json status={resp.status} body={raw[:120]!r}"
                ) from exc
            if resp.status != 200:
                raise RuntimeError(f"jupiter_quote_{resp.status}:{data}")
            if not data.get("outAmount"):
                raise RuntimeError(f"jupiter_no_route:{data}")
            return data

    async def _jupiter_quote_out(
        self, input_mint: str, output_mint: str, amount: int, slippage_bps: int
    ) -> int:
        try:
            quote = await self._jupiter_quote(input_mint, output_mint, amount, slippage_bps)
            return int(quote.get("outAmount") or 0)
        except Exception as exc:
            logger.debug("jupiter quote-out failed: %s", exc)
            return 0

    async def _jupiter_swap(
        self,
        input_mint: str,
        output_mint: str,
        amount: int,
        slippage_bps: int,
        priority_fee_sol: float,
    ) -> str:
        quote = await self._jupiter_quote(input_mint, output_mint, amount, slippage_bps)
        if self.cfg.dry_run:
            # Quote validates the route; do not build/send a swap tx.
            logger.info(
                "[dry_run] Jupiter swap %s → %s amount=%s slip=%sbps tip=%s",
                input_mint,
                output_mint,
                amount,
                slippage_bps,
                priority_fee_sol,
            )
            return "dry_run_jupiter_swap"

        tip_lamports = int(priority_fee_sol * LAMPORTS_PER_SOL)
        payload = {
            "quoteResponse": quote,
            "userPublicKey": self.client.address,
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": tip_lamports,
        }
        session = await self._session()
        async with session.post(self.cfg.jupiter_swap, json=payload, timeout=20) as resp:
            raw_body = await resp.read()
            if not raw_body:
                raise RuntimeError(f"jupiter_swap_empty_body status={resp.status}")
            try:
                data = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    f"jupiter_swap_non_json status={resp.status} body={raw_body[:120]!r}"
                ) from exc
            if resp.status != 200 or "swapTransaction" not in data:
                raise RuntimeError(f"jupiter_swap_error:{data}")
            raw = base64.b64decode(data["swapTransaction"])
            signed = self.client.sign_versioned_tx_bytes(raw)
            return await self.client.send_versioned_tx(signed)

    async def _dexscreener_price_lamports_per_token(self, token: str) -> float:
        """Fallback mark: DexScreener priceNative (SOL per whole token) / 10**decimals."""
        session = await self._session()
        url = f"https://api.dexscreener.com/latest/dex/tokens/{token}"
        async with session.get(url, timeout=10) as resp:
            if resp.status != 200:
                raise RuntimeError(f"dexscreener_http_{resp.status}")
            data = await resp.json()
        pairs = data.get("pairs") or []
        if not pairs:
            return 0.0
        best = max(
            pairs,
            key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0),
        )
        native = float(best.get("priceNative") or 0)
        if native <= 0:
            return 0.0
        decimals = await self.client.mint_decimals(token)
        if decimals is None:
            decimals = 6
        # SOL per whole token → lamports per raw unit
        return (native * LAMPORTS_PER_SOL) / (10 ** int(decimals))

    def _fee_bps(self) -> int:
        return int(getattr(self.cfg, "pump_fee_bps", None) or DEFAULT_FEE_BPS)

    def _mark_cache_ttl(self) -> float:
        return float(
            getattr(self.cfg, "mark_cache_ttl_seconds", None)
            or getattr(self.cfg, "mark_jupiter_cache_seconds", None)
            or 1.5
        )

    async def _curve_sell_quote(
        self, token: str, amount: int
    ) -> tuple[int, str] | None:
        """Return (sol_out_lamports, phase) from bonding-curve account, or None."""
        try:
            pda = bonding_curve_pda(token)
            data = await self.client.get_account_data(pda)
        except Exception as exc:
            logger.debug("curve account read failed for %s: %s", token[:8], exc)
            return None
        if not data:
            # No bonding-curve account → not on pump curve (or closed).
            self._phase_cache[token] = "migrated"
            return (0, "migrated")
        state = parse_bonding_curve(data)
        if state is None:
            self._phase_cache[token] = "migrated"
            return (0, "migrated")
        if state.migrated or not state.tradeable:
            self._phase_cache[token] = "migrated"
            return (0, "migrated")
        sol_out = sell_sol_lamports(state, amount, self._fee_bps())
        self._phase_cache[token] = "curve"
        return (sol_out, "curve")

    async def _jupiter_mark_quote(
        self, token: str, amount: int, *, urgent: bool
    ) -> tuple[int, float, bool] | None:
        """Full-size Jupiter token→SOL quote with short TTL cache.

        Returns (sol_out, price, from_cache) or None.
        """
        key = (token, int(amount))
        ttl = self._mark_cache_ttl()
        now = time.monotonic()
        cached = self._jup_mark_cache.get(key)
        if cached is not None and not urgent:
            ts, sol_out, price = cached
            if now - ts < ttl and sol_out > 0 and price > 0:
                return sol_out, price, True

        out = await self._jupiter_quote_out(
            token, WSOL_MINT, amount, self.cfg.slippage_bps
        )
        if out > 0 and amount > 0:
            price = out / amount
            self._jup_mark_cache[key] = (now, out, price)
            return out, price, False
        return None

    async def executable_mark(
        self,
        token: str,
        amount: int,
        *,
        urgent: bool = False,
    ) -> MarkQuote:
        """Phase-aware sellable mark for the exact token amount.

        Pre-migrate: bonding-curve constant-product (Helius getAccountInfo).
        Post-migrate: Jupiter quote for `amount` (cached ~1–2s; urgent bypasses).
        Fallback: DexScreener mid (last resort).
        """
        amount = max(int(amount or 0), 0)
        if amount <= 0:
            return MarkQuote(0.0, 0, 0, "none", "unknown")

        phase = self._phase_cache.get(token, "unknown")

        # Prefer curve math unless we already know this mint graduated.
        if phase != "migrated":
            curve = await self._curve_sell_quote(token, amount)
            if curve is not None:
                sol_out, curve_phase = curve
                if curve_phase == "curve" and sol_out > 0:
                    price = sol_out / amount
                    logger.debug(
                        "mark_source=bonding_curve mint=%s amount=%s sol_out=%s",
                        token[:8],
                        amount,
                        sol_out,
                    )
                    return MarkQuote(price, sol_out, amount, "bonding_curve", "curve")
                # Migrated (or zero out on complete curve) → fall through to Jupiter.
                phase = "migrated"
                self._phase_cache[token] = "migrated"

        jup = await self._jupiter_mark_quote(token, amount, urgent=urgent)
        if jup is not None:
            sol_out, price, from_cache = jup
            if phase == "unknown":
                phase = "migrated"
            source = "jupiter_cache" if from_cache else "jupiter"
            logger.debug(
                "mark_source=%s mint=%s amount=%s sol_out=%s urgent=%s",
                source,
                token[:8],
                amount,
                sol_out,
                urgent,
            )
            return MarkQuote(
                price, sol_out, amount, source, phase, from_cache=from_cache
            )

        # Last resort — mid price, not size-aware.
        try:
            dex_px = await self._dexscreener_price_lamports_per_token(token)
            if dex_px > 0:
                sol_out = int(dex_px * amount)
                logger.info(
                    "mark_source=dexscreener mint=%s amount=%s (Jupiter/curve unavailable)",
                    token[:8],
                    amount,
                )
                return MarkQuote(dex_px, sol_out, amount, "dexscreener", phase)
        except Exception as exc:
            logger.debug("dexscreener mark failed for %s: %s", token, exc)

        return MarkQuote(0.0, 0, amount, "none", phase)

    async def price_lamports_per_token(
        self,
        token: str,
        sample_token_amount: int | None = None,
        *,
        urgent: bool = False,
    ) -> float:
        """Lamports of SOL per 1 raw token unit (executable mark when amount given)."""
        amount_in = sample_token_amount
        if amount_in is None or amount_in <= 0:
            bal = await self.client.token_balance(token)
            amount_in = max(int(bal), 1)
        quote = await self.executable_mark(token, int(amount_in), urgent=urgent)
        return quote.price_lamports_per_token


# Re-export helper used by positions / logs
__all__ = [
    "Trader",
    "TradeResult",
    "MarkQuote",
    "lamports_to_sol",
    "is_retryable_error",
]
