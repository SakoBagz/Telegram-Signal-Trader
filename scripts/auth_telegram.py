#!/usr/bin/env python3
"""One-time Telegram login. Creates a Telethon session file."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.config import load_config  # noqa: E402
from telethon import TelegramClient  # noqa: E402


async def main() -> None:
    cfg = load_config()
    if not cfg.telegram_api_id or not cfg.telegram_api_hash:
        print("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env first")
        sys.exit(1)

    client = TelegramClient(cfg.telegram_session, cfg.telegram_api_id, cfg.telegram_api_hash)
    await client.start()
    me = await client.get_me()
    print(f"Logged in as {me.username or me.id}")
    print(f"Session saved as: {cfg.telegram_session}.session")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
