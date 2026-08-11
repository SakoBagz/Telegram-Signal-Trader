from __future__ import annotations

import asyncio
import base64
import json
import logging
import time

import base58
from solana.rpc.async_api import AsyncClient
from solana.rpc.commitment import Confirmed, Processed
from solana.rpc.models import TokenAccountOpts, TxOpts
from solders.keypair import Keypair
from solders.pubkey import Pubkey
from solders.rpc.responses import SignatureNotification, SubscriptionResult
from solders.signature import Signature
from solders.transaction import VersionedTransaction

from .config import (
    LAMPORTS_PER_SOL,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    AppConfig,
)
from .rpc_limiter import RpcRateLimiter, get_shared_limiter

logger = logging.getLogger(__name__)

TOKEN_PROGRAM = Pubkey.from_string(TOKEN_PROGRAM_ID)
TOKEN_2022_PROGRAM = Pubkey.from_string(TOKEN_2022_PROGRAM_ID)

# Brief SOL balance cache to avoid redundant getBalance RPCs on the hot path.
_SOL_BALANCE_CACHE_TTL = 3.0


class BalanceReadError(RuntimeError):
    """RPC failed while reading token balance — never treat this as zero."""


def parse_keypair(secret: str) -> Keypair:
    secret = secret.strip()
    if not secret:
        raise ValueError("SOLANA_PRIVATE_KEY is empty")
    if secret.startswith("["):
        raw = bytes(json.loads(secret))
        return Keypair.from_bytes(raw)
    try:
        return Keypair.from_base58_string(secret)
    except Exception:
        raw = base58.b58decode(secret)
        return Keypair.from_bytes(raw)


def lamports_to_sol(lamports: int | float | None) -> float | None:
    if lamports is None:
        return None
    return float(lamports) / LAMPORTS_PER_SOL


class SolanaClient:
    def __init__(self, cfg: AppConfig, limiter: RpcRateLimiter | None = None):
        self.cfg = cfg
        self.keypair = parse_keypair(cfg.private_key)
        self.pubkey = self.keypair.pubkey()
        self.address = str(self.pubkey)
        self.rpc: AsyncClient | None = None
        self._sol_balance_cache: tuple[float, int] | None = None  # (monotonic_ts, lamports)
        max_rps = float(getattr(cfg, "rpc_max_rps", 12.0) or 0.0)
        self.limiter = limiter if limiter is not None else get_shared_limiter()
        self.limiter.configure(max_rps=max_rps)

    async def connect(self) -> None:
        max_rps = float(getattr(self.cfg, "rpc_max_rps", 12.0) or 0.0)
        self.limiter.configure(max_rps=max_rps)
        # solana-py AsyncLimiter (req/s) as a first gate; our shared limiter
        # also spaces + applies 429 cooldowns across all call sites.
        kw: dict = {"commitment": Confirmed}
        if max_rps > 0:
            kw["rate_limit"] = max_rps
        try:
            self.rpc = AsyncClient(self.cfg.rpc_url, **kw)
        except TypeError:
            # Older solana-py without rate_limit kw.
            self.rpc = AsyncClient(self.cfg.rpc_url, commitment=Confirmed)
        self._install_rpc_gate()
        ok = await self.rpc.is_connected()
        if not ok:
            logger.warning("RPC connectivity check failed for %s", self.cfg.rpc_url)

    def _install_rpc_gate(self) -> None:
        """Wrap the HTTP provider so every POST goes through shared 429 backoff."""
        if self.rpc is None:
            return
        provider = getattr(self.rpc, "_provider", None)
        if provider is None:
            return
        if getattr(provider, "_copy_trader_gate_installed", False):
            return
        orig = provider._post_request_once
        limiter = self.limiter

        async def _gated(content: str, headers: dict[str, str]):
            await limiter.acquire()
            try:
                resp = await orig(content, headers)
            except Exception as exc:
                limiter.note_error(exc)
                raise
            status = getattr(resp, "status_code", None)
            if status == 429:
                retry_after = None
                headers_obj = getattr(resp, "headers", None)
                if headers_obj is not None:
                    raw = headers_obj.get("Retry-After") or headers_obj.get("retry-after")
                    if raw is not None:
                        try:
                            retry_after = float(raw)
                        except (TypeError, ValueError):
                            retry_after = None
                limiter.note_429(retry_after, detail=f"http_{status}")
            elif status is not None and int(status) < 400:
                limiter.note_success()
            return resp

        provider._post_request_once = _gated  # type: ignore[method-assign]
        provider._copy_trader_gate_installed = True

    async def close(self) -> None:
        if self.rpc:
            await self.rpc.close()
            self.rpc = None

    def _require_rpc(self) -> AsyncClient:
        if self.rpc is None:
            raise RuntimeError("SolanaClient not connected")
        return self.rpc

    def invalidate_sol_balance_cache(self) -> None:
        self._sol_balance_cache = None

    async def sol_balance(self, *, use_cache: bool = True) -> int:
        if use_cache and self._sol_balance_cache is not None:
            ts, lamports = self._sol_balance_cache
            if time.monotonic() - ts < _SOL_BALANCE_CACHE_TTL:
                return lamports
        rpc = self._require_rpc()
        resp = await rpc.get_balance(self.pubkey)
        lamports = int(resp.value)
        self._sol_balance_cache = (time.monotonic(), lamports)
        return lamports

    async def get_latest_blockhash(self) -> str:
        rpc = self._require_rpc()
        resp = await rpc.get_latest_blockhash()
        return str(resp.value.blockhash)

    async def get_account_owner(self, mint: str) -> str | None:
        rpc = self._require_rpc()
        resp = await rpc.get_account_info(Pubkey.from_string(mint))
        if resp.value is None:
            return None
        return str(resp.value.owner)

    async def get_account_data(self, address: str | Pubkey) -> bytes | None:
        """Raw account data bytes, or None if missing / RPC error."""
        rpc = self._require_rpc()
        pk = address if isinstance(address, Pubkey) else Pubkey.from_string(address)
        try:
            resp = await rpc.get_account_info(pk, encoding="base64")
        except TypeError:
            # Older solana-py: encoding is positional / unsupported kw.
            try:
                resp = await rpc.get_account_info(pk)
            except Exception as exc:
                logger.debug("get_account_data failed for %s: %s", pk, exc)
                return None
        except Exception as exc:
            logger.debug("get_account_data failed for %s: %s", pk, exc)
            return None
        if resp.value is None:
            return None
        data = resp.value.data
        if isinstance(data, (bytes, bytearray)):
            return bytes(data)
        # RPC JSON form: [base64_str, "base64"]
        if isinstance(data, (list, tuple)) and data:
            first = data[0]
            if isinstance(first, (bytes, bytearray)):
                return bytes(first)
            if isinstance(first, str):
                try:
                    return base64.b64decode(first)
                except Exception:
                    return None
        try:
            return bytes(data)
        except Exception:
            return None

    async def is_token_mint(self, mint: str) -> bool:
        owner = await self.get_account_owner(mint)
        if owner is None:
            return False
        return owner in (TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID)

    async def mint_decimals(self, mint: str) -> int | None:
        """Read SPL mint decimals from on-chain mint account data."""
        rpc = self._require_rpc()
        try:
            resp = await rpc.get_account_info_json_parsed(Pubkey.from_string(mint))
            if resp.value is None:
                return None
            data = resp.value.data
            parsed = getattr(data, "parsed", None)
            if isinstance(data, dict):
                parsed = data.get("parsed")
            if isinstance(parsed, dict):
                info = parsed.get("info") or {}
                dec = info.get("decimals")
                if dec is not None:
                    return int(dec)
        except Exception as exc:
            logger.debug("mint_decimals failed for %s: %s", mint, exc)
        return None

    async def token_balance(self, mint: str) -> int:
        """Raw token amount for this wallet (Token or Token-2022, not both).

        Returns 0 only when the RPC successfully reports no / empty token accounts.
        Raises BalanceReadError on RPC failures (e.g. 429) so callers never treat
        a failed read as an empty bag.
        """
        rpc = self._require_rpc()
        mint_pk = Pubkey.from_string(mint)
        programs = (TOKEN_PROGRAM, TOKEN_2022_PROGRAM)
        owner_known = False
        # Prefer the mint's actual owner program to avoid double-counting.
        try:
            info = await rpc.get_account_info_json_parsed(mint_pk)
            if info.value is not None:
                owner = str(info.value.owner)
                if owner == TOKEN_PROGRAM_ID:
                    programs = (TOKEN_PROGRAM,)
                    owner_known = True
                elif owner == TOKEN_2022_PROGRAM_ID:
                    programs = (TOKEN_2022_PROGRAM,)
                    owner_known = True
        except Exception as exc:
            logger.warning("mint owner lookup failed for %s: %s", mint, exc)

        total = 0
        seen: set[str] = set()
        successes = 0
        errors: list[str] = []
        for program in programs:
            try:
                opts = TokenAccountOpts(mint=mint_pk, program_id=program, encoding="jsonParsed")
                resp = await rpc.get_token_accounts_by_owner_json_parsed(self.pubkey, opts)
                successes += 1
                for acct in resp.value or []:
                    key = str(acct.pubkey)
                    if key in seen:
                        continue
                    seen.add(key)
                    parsed = acct.account.data.parsed
                    info = parsed.get("info", {}) if isinstance(parsed, dict) else {}
                    amount = info.get("tokenAmount", {}).get("amount", 0)
                    total += int(amount)
            except Exception as exc:
                errors.append(f"{program}: {exc}")
                logger.warning(
                    "token_balance RPC failed mint=%s program=%s: %s",
                    mint[:8],
                    program,
                    exc,
                )

        if successes == 0:
            detail = "; ".join(errors) if errors else "no program queried"
            raise BalanceReadError(f"token_balance failed for {mint}: {detail}")
        # Prefer-known owner: any failure there already raised via successes==0.
        # Unknown owner: if one program failed while another returned 0, the bag
        # might live on the failed program — do not treat as empty.
        if not owner_known and errors and total == 0:
            raise BalanceReadError(
                f"token_balance incomplete for {mint} (partial RPC failure, zero so far): "
                + "; ".join(errors)
            )
        return total

    async def send_versioned_tx(self, tx: VersionedTransaction) -> str:
        rpc = self._require_rpc()
        raw = bytes(tx)
        opts = TxOpts(
            skip_preflight=self.cfg.skip_preflight,
            preflight_commitment=Processed,
            max_retries=2,
        )
        resp = await rpc.send_raw_transaction(raw, opts=opts)
        # Balance will change after send — drop short-lived cache.
        self.invalidate_sol_balance_cache()
        return str(resp.value)

    def sign_versioned_tx_bytes(self, raw_tx: bytes) -> VersionedTransaction:
        tx = VersionedTransaction.from_bytes(raw_tx)
        return VersionedTransaction(tx.message, [self.keypair])

    def _status_accepted(self, status: object) -> bool | None:
        """Return True if confirmed-enough, False if erred, None if still pending."""
        if status is None:
            return None
        err = getattr(status, "err", None)
        if err is not None:
            return False
        conf = getattr(status, "confirmation_status", None)
        conf_s = str(conf).lower() if conf is not None else ""
        if (
            "processed" in conf_s
            or "confirmed" in conf_s
            or "finalized" in conf_s
            or getattr(status, "confirmations", None) is not None
            or conf is None
        ):
            return True
        return None

    async def _confirm_via_poll(self, signature: str, timeout: float) -> bool:
        rpc = self._require_rpc()
        sig = Signature.from_string(signature)
        interval = max(float(self.cfg.confirm_poll_interval), 0.05)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            try:
                resp = await rpc.get_signature_statuses([sig])
                statuses = resp.value or []
                status = statuses[0] if statuses else None
                accepted = self._status_accepted(status)
                if accepted is True:
                    return True
                if accepted is False:
                    err = getattr(status, "err", None)
                    logger.warning("tx %s erred: %s", signature, err)
                    raise RuntimeError(f"tx_failed:{signature}:{err}")
            except RuntimeError:
                raise
            except Exception as exc:
                logger.debug("confirm poll failed: %s", exc)
            await asyncio.sleep(interval)
        raise TimeoutError(f"poll confirm timeout after {timeout}s")

    async def _confirm_via_ws(self, signature: str, timeout: float) -> bool:
        from solana.rpc.websocket_api import connect

        sig = Signature.from_string(signature)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with connect(self.cfg.ws_rpc_url) as ws:
            await ws.signature_subscribe(sig, commitment=Processed)
            while loop.time() < deadline:
                remaining = max(deadline - loop.time(), 0.05)
                try:
                    msgs = await asyncio.wait_for(ws.recv(), timeout=remaining)
                except asyncio.TimeoutError:
                    break
                for msg in msgs:
                    if isinstance(msg, SubscriptionResult):
                        continue
                    if isinstance(msg, SignatureNotification):
                        value = msg.result.value
                        err = getattr(value, "err", None) if value is not None else None
                        if err is not None:
                            logger.warning("tx %s erred (ws): %s", signature, err)
                            raise RuntimeError(f"tx_failed:{signature}:{err}")
                        return True
        raise TimeoutError(f"ws confirm timeout after {timeout}s")

    async def signature_status(self, signature: str) -> str:
        """One-shot status: 'ok' | 'err' | 'pending' | 'unknown'."""
        try:
            rpc = self._require_rpc()
            sig = Signature.from_string(signature)
            resp = await rpc.get_signature_statuses([sig])
            statuses = resp.value or []
            status = statuses[0] if statuses else None
            if status is None:
                return "pending"
            if getattr(status, "err", None) is not None:
                return "err"
            accepted = self._status_accepted(status)
            if accepted is True:
                return "ok"
            if accepted is False:
                return "err"
            return "pending"
        except Exception as exc:
            logger.debug("signature_status failed for %s: %s", signature, exc)
            return "unknown"

    async def confirm_signature(self, signature: str, timeout: float | None = None) -> bool:
        timeout = timeout if timeout is not None else self.cfg.confirm_timeout_seconds
        tasks: set[asyncio.Task[bool]] = {
            asyncio.create_task(self._confirm_via_poll(signature, timeout), name="confirm_poll")
        }
        if self.cfg.ws_rpc_url:
            tasks.add(
                asyncio.create_task(self._confirm_via_ws(signature, timeout), name="confirm_ws")
            )

        while tasks:
            done, tasks = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                try:
                    result = task.result()
                except RuntimeError:
                    for pending in tasks:
                        pending.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
                    raise
                except Exception as exc:
                    logger.debug("confirm path failed: %s", exc)
                    continue
                for pending in tasks:
                    pending.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                return result

        logger.warning("tx %s confirm timeout after %ss", signature, timeout)
        return False
