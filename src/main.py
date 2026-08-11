from __future__ import annotations

import asyncio
import logging
import os
import sys
import time

from telethon.tl.custom.message import Message

from .ca_parser import normalize_mint
from .config import ROOT, load_config
from .positions import PositionManager
from .solana_client import SolanaClient, lamports_to_sol
from .telegram_listener import TelegramListener
from .trade_log import TradeLog
from .trader import Trader
from .verifier import RouteInfo, VerifyResult, find_route, verify_token

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("main")


def _lock_file(fh) -> None:
    """Exclusive non-blocking lock; works on Windows and Unix."""
    if os.name == "nt":
        import msvcrt

        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write("0")
            fh.flush()
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fh) -> None:
    if os.name == "nt":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _acquire_singleton_lock() -> object:
    """Prevent a second bot from locking the Telethon SQLite session."""
    lock_path = ROOT / "data" / "bot.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    try:
        _lock_file(fh)
    except OSError:
        logger.error(
            "Another bot instance is already running (lock %s). "
            "Stop it first, then retry.",
            lock_path,
        )
        sys.exit(1)
    # On Windows, keep byte 0 locked; write the PID after it.
    if os.name == "nt":
        fh.seek(1)
        fh.truncate()
    else:
        fh.seek(0)
        fh.truncate()
    fh.write(str(os.getpid()))
    fh.flush()
    return fh


async def run() -> None:
    singleton = _acquire_singleton_lock()
    cfg = load_config()
    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        logger.error("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env")
        sys.exit(1)
    if not cfg.private_key:
        logger.error("Set SOLANA_PRIVATE_KEY in .env")
        sys.exit(1)

    trade_log = TradeLog(cfg.trades_path)
    client = SolanaClient(cfg)
    await client.connect()
    trader = Trader(cfg, client)
    positions = PositionManager(cfg, trader, trade_log=trade_log)
    positions.load()
    positions.start()

    bal = await client.sol_balance()
    logger.info(
        "Ready dry_run=%s wallet=%s sol_balance=%s channel=@%s "
        "spend=%.0f%% max_pos=%s cooldown=%ss pump_only=%s trades_log=%s",
        cfg.dry_run,
        client.address,
        lamports_to_sol(bal),
        cfg.telegram_channel,
        cfg.sol_spend_pct * 100,
        cfg.max_concurrent_positions or "unlimited",
        int(cfg.entry_cooldown_seconds),
        cfg.require_pump_suffix,
        cfg.trades_path,
    )
    trade_log.write(
        "bot_start",
        dry_run=cfg.dry_run,
        wallet=client.address,
        sol_balance_lamports=bal,
        sol_balance=lamports_to_sol(bal),
        channel=cfg.telegram_channel,
    )

    # Serialize buys so budget / balance stays consistent under burst messages.
    buy_lock = asyncio.Lock()

    async def on_ca(ca: str, message: Message) -> None:
        token = normalize_mint(ca)
        if not token:
            return

        trade_log.write(
            "ca_detected",
            dry_run=cfg.dry_run,
            token=token,
            message_id=message.id,
            chat_id=message.chat_id,
        )

        if cfg.require_pump_suffix and not token.endswith("pump"):
            logger.info("Ignoring CA %s — require_pump_suffix", token)
            trade_log.write(
                "ca_ignored",
                dry_run=cfg.dry_run,
                token=token,
                reason="not_pump_suffix",
                message_id=message.id,
            )
            return

        if cfg.ignore_existing_positions and positions.has_token(token):
            logger.info("Ignoring CA %s — already have an open position", token)
            trade_log.write(
                "ca_ignored",
                dry_run=cfg.dry_run,
                token=token,
                reason="existing_position",
                message_id=message.id,
            )
            return

        async with buy_lock:
            if cfg.ignore_existing_positions and positions.has_token(token):
                logger.info("Ignoring CA %s — position opened concurrently", token)
                trade_log.write(
                    "ca_ignored",
                    dry_run=cfg.dry_run,
                    token=token,
                    reason="existing_position_locked",
                    message_id=message.id,
                )
                return

            if cfg.max_concurrent_positions > 0 and positions.open_count() >= cfg.max_concurrent_positions:
                logger.info(
                    "Ignoring CA %s — max concurrent positions (%s)",
                    token,
                    cfg.max_concurrent_positions,
                )
                trade_log.write(
                    "ca_ignored",
                    dry_run=cfg.dry_run,
                    token=token,
                    reason="max_concurrent",
                    open_count=positions.open_count(),
                    message_id=message.id,
                )
                return

            if cfg.entry_cooldown_seconds > 0:
                last = positions.last_entry_at()
                if last is not None:
                    elapsed = time.time() - last
                    if elapsed < cfg.entry_cooldown_seconds:
                        remaining = cfg.entry_cooldown_seconds - elapsed
                        logger.info(
                            "Ignoring CA %s — entry cooldown (%.0fs remaining)",
                            token,
                            remaining,
                        )
                        trade_log.write(
                            "ca_ignored",
                            dry_run=cfg.dry_run,
                            token=token,
                            reason="entry_cooldown",
                            remaining_seconds=remaining,
                            message_id=message.id,
                        )
                        return

            if cfg.skip_mint_verify_for_pump and token.endswith("pump"):
                # Pump CAs already passed require_pump_suffix — skip mint RPC.
                verified = VerifyResult(ok=True, token=token, symbol=token[:6], decimals=0)
                route = RouteInfo(kind="pumpportal")
                logger.info(
                    "Fast-path buy %s (%s) pumpportal msg=%s (skip verify)",
                    verified.symbol,
                    token,
                    message.id,
                )
            else:
                verified = await verify_token(client, token)
                if not verified.ok:
                    logger.warning("Verify failed %s reason=%s", token, verified.reason)
                    trade_log.write(
                        "verify_failed",
                        dry_run=cfg.dry_run,
                        token=token,
                        reason=verified.reason,
                        message_id=message.id,
                    )
                    return

                route = await find_route(client, token, cfg)
                if route is None:
                    logger.warning("no_route for %s (%s)", verified.symbol, token)
                    trade_log.write(
                        "no_route",
                        dry_run=cfg.dry_run,
                        token=token,
                        symbol=verified.symbol,
                        message_id=message.id,
                    )
                    return

                logger.info(
                    "Buying %s (%s) preferring %s from msg=%s",
                    verified.symbol,
                    token,
                    route.kind,
                    message.id,
                )

            result = await trader.buy(token, route=route)
            if not result.ok:
                logger.error("Buy failed %s: %s", token, result.reason)
                event = "no_route" if str(result.reason).startswith("no_route") else "buy_failed"
                trade_log.write(
                    event,
                    dry_run=cfg.dry_run,
                    token=token,
                    symbol=verified.symbol,
                    reason=result.reason,
                    route=result.route or route.kind,
                    message_id=message.id,
                    tx_hash=result.tx_hash,
                )
                return

            logger.info(
                "Buy ok %s via %s tx=%s",
                token,
                result.route or route.kind,
                result.tx_hash or "-",
            )

            amount = result.token_amount
            if amount <= 0 and not cfg.dry_run:
                amount = await client.token_balance(token)
            if amount <= 0 and cfg.dry_run:
                amount = 1

            entry = result.entry_price_lamports_per_token
            if (
                cfg.mark_entry_use_wallet_cost
                and result.wallet_cost_lamports > 0
                and amount > 0
            ):
                entry = result.wallet_cost_lamports / amount
            elif entry <= 0 and amount > 0 and result.sol_in_lamports > 0:
                entry = result.sol_in_lamports / amount

            await positions.open_from_buy(
                token=token,
                symbol=verified.symbol,
                route_kind=result.route or route.kind,
                route_fee=result.fee if result.fee is not None else route.fee,
                entry_price=entry,
                amount=amount,
                buy_tx=result.tx_hash,
                pair_or_pool=result.pair_or_pool or route.pair_or_pool,
                sol_in_lamports=result.sol_in_lamports,
                wallet_cost_lamports=result.wallet_cost_lamports or None,
                message_id=message.id,
            )

    listener = TelegramListener(cfg, on_ca)
    try:
        await listener.start()
    finally:
        trade_log.write("bot_stop", dry_run=cfg.dry_run)
        await positions.stop()
        await trader.close()
        await client.close()
        try:
            _unlock_file(singleton)
            singleton.close()
        except Exception:
            pass


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Shutting down")


if __name__ == "__main__":
    main()
