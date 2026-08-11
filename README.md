# Telegram Signal Trader

Async Python bot that listens to a Telegram channel for Solana / pump.fun contract addresses, verifies mints, executes buys, and manages exits with configurable take-profit / stop-loss logic.

Built as a personal systems project covering **event-driven automation**, **Solana transaction construction**, **RPC resilience**, and **position risk controls**.

> **Risk warning:** Memecoins can rug or go to zero. High slippage and concurrent positions can lose most of a wallet quickly. Always start in `dry_run` with a small dedicated wallet.

## Highlights

- **Telegram ingestion** — Telethon user-session listener; extracts mint addresses from text and common explorer / pump.fun URLs
- **Trade routing** — PumpPortal `trade-local` primary route with Jupiter quote/swap fallback
- **Execution resilience** — slippage ladder, dynamic priority fees, buy/sell confirmation recovery, empty-balance safeguards
- **Risk controls** — max concurrent positions, entry cooldown, signal-age filter, max hold time, optional trail / giveback exits
- **Ops-friendly** — YAML config, dotenv secrets, append-only trade log, process lock to avoid duplicate bots
- **Tested core paths** — pytest coverage for exits, concurrency, RPC limiting, buy attribution, and monitor resilience

## Architecture

```
Telegram channel
       │
       ▼
┌──────────────────┐
│ telegram_listener│  Telethon events
└────────┬─────────┘
         │ mint CA
         ▼
┌──────────────────┐
│   ca_parser +    │  normalize / filter
│    verifier      │  mint + route probe
└────────┬─────────┘
         │
         ▼
┌──────────────────┐     ┌─────────────────┐
│     trader       │────▶│  PumpPortal /   │
│                  │     │  Jupiter swaps  │
└────────┬─────────┘     └─────────────────┘
         │
         ▼
┌──────────────────┐
│ position manager │  TP / SL / hold / trail
│ + mark pricing   │  bonding curve → Jupiter → DexScreener
└──────────────────┘
```

## Tech stack

| Area | Choices |
|------|---------|
| Language | Python 3.11+ |
| Telegram | Telethon |
| Solana | `solana` / `solders` |
| Async HTTP | aiohttp |
| Config | YAML + python-dotenv |
| Tests | pytest + pytest-asyncio |

## Quick start

### 1. Environment

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
cp .env.example .env
```

### 2. Fill `.env` (local only)

```env
TELEGRAM_API_ID=
TELEGRAM_API_HASH=
TELEGRAM_SESSION=telegram_signal_trader
SOLANA_PRIVATE_KEY=
RPC_URL=https://api.mainnet-beta.solana.com
```

Get Telegram API credentials from [my.telegram.org](https://my.telegram.org). Use a **dedicated** Solana trading wallet. Prefer a paid RPC provider for latency; keep API keys only in `.env`.

### 3. Configure the channel

Edit `config.yaml`:

```yaml
telegram:
  channel: YOUR_TELEGRAM_CHANNEL   # username without @
trade:
  dry_run: true                    # keep true until verified
```

### 4. Telegram login (once)

```bash
python scripts/auth_telegram.py
```

Creates a local `*.session` file (gitignored).

### 5. Run

```bash
python -m src
```

With `dry_run: true` you get detection / simulated trade logs and **no on-chain swaps**.

### 6. Tests

```bash
pytest
```

## Configuration knobs

| Key | Purpose |
|-----|---------|
| `trade.dry_run` | Simulate buys/sells without broadcasting |
| `trade.sol_spend_pct` | Fraction of wallet SOL per entry |
| `trade.sol_reserve` | SOL reserved for fees / rent |
| `trade.slippage_*` | Slippage retry ladder (basis points) |
| `trade_filters.max_concurrent_positions` | Cap open positions |
| `trade_filters.entry_cooldown_seconds` | Min time between entries |
| `exits.take_profit` / `stop_loss` | Exit ladder |
| `exits.max_hold_hours` | Time-based flatten |

## Project layout

```
src/                 Application code
  main.py            Orchestration + signal handling
  telegram_listener.py
  ca_parser.py
  verifier.py
  trader.py          Buy / sell / mark pricing
  positions.py       Open position state
  solana_client.py   RPC + signing helpers
  rpc_limiter.py     RPS gate + 429 backoff
  pump_curve.py      Bonding-curve mark math
scripts/
  auth_telegram.py   One-time Telethon login
tests/               Unit / async tests
config.yaml          Non-secret runtime settings
.env.example         Secret template
SECURITY.md          Secret-handling policy
```

## Security

See [SECURITY.md](SECURITY.md). In short:

- Never commit `.env` or `*.session`
- Never commit live `data/positions.json` / `data/trades.jsonl`
- Rotate any key that may have been exposed
- Keep `dry_run: true` until you understand signal quality

## Disclaimer

This software is for educational / portfolio demonstration. Cryptocurrency trading is high risk. You are solely responsible for any funds used with this code.
