"""Pump.fun bonding-curve PDA + local constant-product sell quotes.

Account layout (after 8-byte Anchor discriminator), from pump-public-docs / pumpfun SDK:

  virtual_token_reserves  u64
  virtual_sol_reserves    u64
  real_token_reserves     u64
  real_sol_reserves       u64
  token_total_supply      u64
  complete                bool
  creator                 pubkey (optional / extended)

Sell math matches pumpfun BondingCurveAccount::get_sell_price:
  sol_raw = amount * virtual_sol / (virtual_token + amount)
  sol_out = sol_raw - sol_raw * fee_bps / 10000
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from solders.pubkey import Pubkey

PUMP_PROGRAM_ID = Pubkey.from_string("6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P")
PUMP_PROGRAM_ID_STR = str(PUMP_PROGRAM_ID)
BONDING_CURVE_SEED = b"bonding-curve"

# Global.fee_basis_points on mainnet (classic flat fee). Dynamic tiers may
# diverge slightly; marks stay within a few bps which is fine for TP/SL.
DEFAULT_SELL_FEE_BPS = 100
DEFAULT_FEE_BPS = DEFAULT_SELL_FEE_BPS  # alias

_U64 = struct.Struct("<Q")


@dataclass(frozen=True)
class BondingCurveState:
    virtual_token_reserves: int
    virtual_sol_reserves: int
    real_token_reserves: int
    real_sol_reserves: int
    token_total_supply: int
    complete: bool

    @property
    def tradeable(self) -> bool:
        return (
            not self.complete
            and self.virtual_token_reserves > 0
            and self.virtual_sol_reserves > 0
        )

    @property
    def migrated(self) -> bool:
        """True when curve is complete or reserves zeroed after graduation."""
        return self.complete or self.virtual_token_reserves == 0


def bonding_curve_pda(mint: str | Pubkey) -> Pubkey:
    mint_pk = mint if isinstance(mint, Pubkey) else Pubkey.from_string(mint)
    pda, _ = Pubkey.find_program_address([BONDING_CURVE_SEED, bytes(mint_pk)], PUMP_PROGRAM_ID)
    return pda


def parse_bonding_curve(data: bytes) -> BondingCurveState | None:
    """Parse raw bonding-curve account bytes. Returns None if too short / bogus."""
    # discriminator (8) + 5 u64 (40) + complete (1) = 49
    if len(data) < 49:
        return None
    off = 8
    fields: list[int] = []
    for _ in range(5):
        fields.append(_U64.unpack_from(data, off)[0])
        off += 8
    complete = bool(data[off])
    return BondingCurveState(
        virtual_token_reserves=fields[0],
        virtual_sol_reserves=fields[1],
        real_token_reserves=fields[2],
        real_sol_reserves=fields[3],
        token_total_supply=fields[4],
        complete=complete,
    )


def sell_sol_lamports(
    state: BondingCurveState,
    token_amount: int,
    fee_bps: int = DEFAULT_SELL_FEE_BPS,
) -> int:
    """Executable SOL out (lamports) for selling `token_amount` raw tokens on-curve."""
    if token_amount <= 0 or not state.tradeable:
        return 0
    n = (int(token_amount) * int(state.virtual_sol_reserves)) // (
        int(state.virtual_token_reserves) + int(token_amount)
    )
    fee = (n * int(fee_bps)) // 10_000
    return max(int(n - fee), 0)


# Alias used by earlier draft imports.
sell_sol_out_lamports = sell_sol_lamports
