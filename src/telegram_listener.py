from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone

from telethon import TelegramClient, events
from telethon.tl.custom.message import Message

from .ca_parser import extract_cas
from .config import AppConfig

logger = logging.getLogger(__name__)

OnCA = Callable[[str, Message], Awaitable[None]]


class TelegramListener:
    def __init__(self, cfg: AppConfig, on_ca: OnCA):
        self.cfg = cfg
        self.on_ca = on_ca
        session_path = str(cfg.telegram_session)
        self.client = TelegramClient(session_path, cfg.telegram_api_id, cfg.telegram_api_hash)
        self._seen_msgs: set[tuple[int, int]] = set()
        self._seen_cas: set[str] = set()
        self._channel_id: int | None = None
        self._listen_started_at: float | None = None

    async def start(self) -> None:
        try:
            await self.client.start()
        except Exception as exc:
            if "database is locked" in str(exc).lower() or type(exc).__name__ == "OperationalError":
                logger.error(
                    "Telegram session DB is locked — another process is using %s.session. "
                    "Stop the other bot (check: lsof %s.session) and retry.",
                    self.cfg.telegram_session,
                    self.cfg.telegram_session,
                )
            raise
        entity = await self.client.get_entity(self.cfg.telegram_channel)
        self._channel_id = int(getattr(entity, "id"))
        self._listen_started_at = time.time()
        logger.info(
            "Listening to @%s (id=%s) max_signal_age=%ss",
            self.cfg.telegram_channel,
            self._channel_id,
            int(self.cfg.max_signal_age_seconds),
        )

        @self.client.on(events.NewMessage(chats=entity))
        async def handler(event: events.NewMessage.Event) -> None:  # type: ignore[name-defined]
            await self._handle(event.message)

        await self.client.run_until_disconnected()

    def _message_age_seconds(self, message: Message) -> float | None:
        msg_date = getattr(message, "date", None)
        if msg_date is None:
            return None
        if msg_date.tzinfo is None:
            msg_date = msg_date.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        return max(0.0, (now - msg_date.astimezone(timezone.utc)).total_seconds())

    async def _handle(self, message: Message) -> None:
        chat_id = int(message.chat_id or 0)
        key = (chat_id, int(message.id))
        if key in self._seen_msgs:
            return
        self._seen_msgs.add(key)

        age = self._message_age_seconds(message)
        max_age = float(self.cfg.max_signal_age_seconds)
        if age is not None and max_age > 0 and age > max_age:
            logger.info(
                "Skip stale msg %s (age=%.0fs > max=%ss) — likely Telethon catch-up",
                message.id,
                age,
                int(max_age),
            )
            return

        text = message.message or ""
        cas = extract_cas(text)
        if not cas:
            return

        for ca in cas:
            if ca in self._seen_cas:
                logger.debug("Skip already-seen CA %s", ca)
                continue
            self._seen_cas.add(ca)
            logger.info(
                "Detected CA %s from msg %s (age=%.1fs)",
                ca,
                message.id,
                age if age is not None else -1.0,
            )
            try:
                await self.on_ca(ca, message)
            except Exception:
                logger.exception("on_ca failed for %s", ca)
