from __future__ import annotations

import re
from typing import Iterable

import base58

# Solana base58 pubkeys are typically 32–44 chars.
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
SOLANA_CA_RE = re.compile(rf"\b([{BASE58_ALPHABET}]{{32,44}})\b")

# Common URL shapes that embed a mint.
URL_MINT_RES = [
    re.compile(
        r"(?:https?://)?(?:www\.)?pump\.fun/(?:coin/)?([1-9A-HJ-NP-Za-km-z]{32,44})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:https?://)?(?:www\.)?dexscreener\.com/solana/([1-9A-HJ-NP-Za-km-z]{32,44})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:https?://)?(?:www\.)?birdeye\.so/token/([1-9A-HJ-NP-Za-km-z]{32,44})",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:https?://)?(?:www\.)?solscan\.io/token/([1-9A-HJ-NP-Za-km-z]{32,44})",
        re.IGNORECASE,
    ),
]

# High-frequency false positives (system programs, wrapped SOL, etc.).
DENYLIST = {
    "11111111111111111111111111111111",
    "So11111111111111111111111111111111111111112",
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
    "ComputeBudget111111111111111111111111111111",
    "SysvarRent111111111111111111111111111111111",
    "SysvarC1ock11111111111111111111111111111111",
    "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",
}


def normalize_mint(addr: str) -> str | None:
    addr = (addr or "").strip()
    if not addr or addr in DENYLIST:
        return None
    try:
        raw = base58.b58decode(addr)
    except Exception:
        return None
    if len(raw) != 32:
        return None
    # Re-encode to canonical form.
    return base58.b58encode(raw).decode("ascii")


def extract_cas(*texts: str | None) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        normalized = normalize_mint(candidate)
        if not normalized or normalized in seen:
            return
        seen.add(normalized)
        found.append(normalized)

    for text in texts:
        if not text:
            continue
        for pattern in URL_MINT_RES:
            for match in pattern.findall(text):
                _add(match)
        for match in SOLANA_CA_RE.findall(text):
            _add(match)

    return found


def dedupe_preserve(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out
