"""Shared RPC rate limiting + 429 backoff for Helius/Solana HTTP RPC.

Prevents confirm/balance poll stampedes from tripping Gatekeeper 429s, then
backing off with Retry-After (when present) or exponential jittered backoff.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

logger = logging.getLogger(__name__)

# Process-wide default — SolanaClient wires cfg values on connect.
_SHARED: "RpcRateLimiter | None" = None


def is_rate_limit_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    if "429" in msg or "too many requests" in msg or "rate limit" in msg:
        return True
    # httpx / httpx2 status code on the exception or wrapped cause
    for candidate in _iter_exception_chain(exc):
        status = getattr(candidate, "status_code", None)
        if status == 429:
            return True
        resp = getattr(candidate, "response", None)
        if resp is not None and getattr(resp, "status_code", None) == 429:
            return True
    return False


def extract_retry_after_seconds(exc: BaseException) -> float | None:
    """Best-effort Retry-After from httpx-style errors (seconds only)."""
    for candidate in _iter_exception_chain(exc):
        resp = getattr(candidate, "response", None)
        if resp is None:
            continue
        headers = getattr(resp, "headers", None)
        if headers is None:
            continue
        raw = None
        try:
            raw = headers.get("Retry-After") or headers.get("retry-after")
        except Exception:
            raw = None
        if raw is None:
            continue
        try:
            return max(float(raw), 0.0)
        except (TypeError, ValueError):
            continue
    return None


def _iter_exception_chain(exc: BaseException):
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        yield cur
        # SolanaRpcException(exc, ...) — original may live in args[0]
        if cur.args and isinstance(cur.args[0], BaseException):
            yield cur.args[0]
        cur = cur.__cause__ or cur.__context__


class RpcRateLimiter:
    """Async gate: min spacing between RPCs + shared 429 cooldown."""

    def __init__(
        self,
        max_rps: float = 12.0,
        *,
        min_backoff: float = 0.25,
        max_backoff: float = 8.0,
        burst_log_cooldown: float = 5.0,
    ) -> None:
        self.max_rps = max(0.0, float(max_rps))
        self.min_backoff = float(min_backoff)
        self.max_backoff = float(max_backoff)
        self.burst_log_cooldown = float(burst_log_cooldown)
        self._lock = asyncio.Lock()
        self._next_slot = 0.0  # monotonic: earliest time a new request may start
        self._backoff_until = 0.0
        self._consec_429 = 0
        self._burst_active = False
        self._last_429_log = 0.0
        self._suppressed_429s = 0

    @property
    def min_interval(self) -> float:
        if self.max_rps <= 0:
            return 0.0
        return 1.0 / self.max_rps

    def configure(self, max_rps: float | None = None) -> None:
        if max_rps is not None:
            self.max_rps = max(0.0, float(max_rps))

    async def acquire(self) -> None:
        """Wait until RPS spacing and any 429 cooldown allow the next RPC."""
        while True:
            async with self._lock:
                now = time.monotonic()
                ready_at = max(self._next_slot, self._backoff_until)
                wait = ready_at - now
                if wait <= 0:
                    # Reserve the next spacing slot now so concurrent waiters stagger.
                    interval = self.min_interval
                    self._next_slot = now + interval
                    return
            await asyncio.sleep(min(wait, 0.25))

    def note_success(self) -> None:
        if self._consec_429 or self._burst_active or self._suppressed_429s:
            if self._suppressed_429s:
                logger.info(
                    "RPC recovered after 429 burst (suppressed %s additional 429 log(s))",
                    self._suppressed_429s,
                )
            self._consec_429 = 0
            self._burst_active = False
            self._suppressed_429s = 0

    def note_429(self, retry_after: float | None = None, *, detail: str = "") -> float:
        """Record a 429 and return the cooldown seconds applied."""
        now = time.monotonic()
        self._consec_429 += 1
        if retry_after is not None and retry_after > 0:
            wait = float(retry_after)
        else:
            # Exponential backoff with full jitter: U(0, min(max, base * 2^n))
            exp = min(self.max_backoff, self.min_backoff * (2 ** max(self._consec_429 - 1, 0)))
            wait = random.uniform(0.0, exp)
            wait = max(wait, self.min_backoff)
        wait = min(max(wait, self.min_backoff), self.max_backoff)
        self._backoff_until = max(self._backoff_until, now + wait)
        # Also push the slot so spacing does not immediately re-stampede.
        self._next_slot = max(self._next_slot, self._backoff_until)

        should_log = (not self._burst_active) or (
            now - self._last_429_log >= self.burst_log_cooldown
        )
        if should_log:
            extra = f" detail={detail}" if detail else ""
            suppressed = self._suppressed_429s
            suffix = f" (suppressed {suppressed} duplicate log(s))" if suppressed else ""
            logger.warning(
                "RPC 429 Too Many Requests — backing off %.2fs (streak=%s, retry_after=%s)%s%s",
                wait,
                self._consec_429,
                retry_after,
                extra,
                suffix,
            )
            self._last_429_log = now
            self._burst_active = True
            self._suppressed_429s = 0
        else:
            self._suppressed_429s += 1
        return wait

    def note_error(self, exc: BaseException) -> float | None:
        """If *exc* is a 429, record backoff and return wait seconds; else None."""
        if not is_rate_limit_error(exc):
            return None
        return self.note_429(extract_retry_after_seconds(exc), detail=str(exc)[:160])


def get_shared_limiter() -> RpcRateLimiter:
    global _SHARED
    if _SHARED is None:
        _SHARED = RpcRateLimiter()
    return _SHARED


def set_shared_limiter(limiter: RpcRateLimiter | None) -> None:
    """Test helper / reconnect hook."""
    global _SHARED
    _SHARED = limiter


async def limited_rpc(awaitable: Any, limiter: RpcRateLimiter | None = None) -> Any:
    """Acquire shared limiter, await *awaitable*, note 429/success."""
    lim = limiter or get_shared_limiter()
    await lim.acquire()
    try:
        result = await awaitable
    except Exception as exc:
        lim.note_error(exc)
        raise
    else:
        lim.note_success()
        return result
