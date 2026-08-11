"""Unit tests for token_balance error propagation (never fake zero)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from solders.keypair import Keypair

from src.config import TOKEN_PROGRAM_ID
from src.solana_client import BalanceReadError, SolanaClient


class _Resp:
    def __init__(self, value):
        self.value = value


def _client_without_rpc(cfg) -> SolanaClient:
    with patch.object(SolanaClient, "__init__", lambda self, c: None):
        client = SolanaClient(cfg)  # type: ignore[call-arg]
    client.cfg = cfg
    client.keypair = Keypair()
    client.pubkey = client.keypair.pubkey()
    client._rpc = None
    client._sol_balance_cache = None
    return client


VALID_MINT = "So11111111111111111111111111111111111111112"


@pytest.mark.asyncio
async def test_token_balance_raises_when_all_programs_fail(cfg):
    client = _client_without_rpc(cfg)

    rpc = MagicMock()
    rpc.get_account_info_json_parsed = AsyncMock(
        side_effect=Exception("mint lookup fail")
    )
    rpc.get_token_accounts_by_owner_json_parsed = AsyncMock(
        side_effect=Exception("429 Too Many Requests")
    )

    with patch.object(client, "_require_rpc", return_value=rpc):
        with pytest.raises(BalanceReadError, match="token_balance failed"):
            await client.token_balance(VALID_MINT)


@pytest.mark.asyncio
async def test_token_balance_returns_zero_on_successful_empty(cfg):
    client = _client_without_rpc(cfg)

    mint_info = MagicMock()
    mint_info.value = MagicMock()
    mint_info.value.owner = TOKEN_PROGRAM_ID

    rpc = MagicMock()
    rpc.get_account_info_json_parsed = AsyncMock(return_value=mint_info)
    rpc.get_token_accounts_by_owner_json_parsed = AsyncMock(return_value=_Resp([]))

    with patch.object(client, "_require_rpc", return_value=rpc):
        bal = await client.token_balance(VALID_MINT)
    assert bal == 0


@pytest.mark.asyncio
async def test_token_balance_partial_failure_with_zero_raises(cfg):
    """Unknown mint owner + program 429 → do not fake zero."""
    client = _client_without_rpc(cfg)

    rpc = MagicMock()
    rpc.get_account_info_json_parsed = AsyncMock(side_effect=Exception("no mint info"))
    rpc.get_token_accounts_by_owner_json_parsed = AsyncMock(
        side_effect=Exception("429")
    )

    with patch.object(client, "_require_rpc", return_value=rpc):
        with pytest.raises(BalanceReadError):
            await client.token_balance(VALID_MINT)
