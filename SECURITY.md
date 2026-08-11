# Security Policy

## Do not commit secrets

This project intentionally keeps credentials out of git:

| Sensitive item | Where it belongs | Never commit |
|---|---|---|
| Telegram `api_id` / `api_hash` | `.env` | Yes |
| Telethon `*.session` files | project root (local) | Yes |
| Solana private key | `.env` | Yes |
| Paid RPC API keys (Helius, QuickNode, etc.) | `.env` (`RPC_URL`) | Yes |
| Live positions / trade journals | `data/` (gitignored) | Yes |

Use `.env.example` as a template. Copy it to `.env` locally:

```bash
cp .env.example .env
```

## Recommended operating practices

1. **Dedicated trading wallet** — never put your main holdings key in this bot.
2. **Start in dry-run** — `trade.dry_run: true` in `config.yaml` until signal parsing looks correct.
3. **Rotate keys if exposed** — if a private key, RPC key, or Telegram API secret ever lands in git, chat history, or a screenshot, rotate it immediately and treat the wallet as compromised.
4. **Least privilege** — fund the trading wallet with only what you are willing to lose on memecoin volatility and rugs.
5. **Session hygiene** — treat `*.session` like a password; deleting it forces a fresh Telegram login.

## Reporting issues

If you find a security concern in this repository (for example a leaked placeholder that looks like a real key), open a GitHub issue without pasting secrets, or contact the maintainer privately.
