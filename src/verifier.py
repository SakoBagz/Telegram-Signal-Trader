from __future__ import annotations

import logging
from dataclasses import dataclass

from .config import AppConfig
from .solana_client import SolanaClient

logger = logging.getLogger(__name__)


@dataclass
class VerifyResult:
    ok: bool
    token: str
    symbol: str = ""
    decimals: int = 0
    reason: str = ""


@dataclass
class RouteInfo:
    kind: str  # "pumpportal" | "jupiter"
    fee: int | None = None
    pair_or_pool: str = ""


async def verify_token(client: SolanaClient, mint: str) -> VerifyResult:
    try:
        if not await client.is_token_mint(mint):
            return VerifyResult(ok=False, token=mint, reason="not_a_token_mint")
        return VerifyResult(ok=True, token=mint, symbol=mint[:6], decimals=0)
    except Exception as exc:
        logger.warning("verify failed for %s: %s", mint, exc)
        return VerifyResult(ok=False, token=mint, reason=f"verify_error:{exc}")


async def find_route(client: SolanaClient, mint: str, cfg: AppConfig | None = None) -> RouteInfo | None:
    """
    Prefer PumpPortal without a full trade-local probe.

    The real buy builds the PumpPortal tx once; Jupiter is a sequential fallback
    inside Trader.buy. Probing both in parallel previously doubled PumpPortal
    latency on the happy path.
    """
    _ = cfg or client.cfg
    logger.debug("route preference pumpportal for %s (no pre-probe)", mint)
    return RouteInfo(kind="pumpportal")
