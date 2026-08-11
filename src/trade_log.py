from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any


class TradeLog:
    """Append-only JSONL trade/event history."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, event: str, **fields: Any) -> None:
        row = {
            "ts": time.time(),
            "ts_iso": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "event": event,
            **{k: v for k, v in fields.items() if v is not None},
        }
        line = json.dumps(row, default=str) + "\n"
        with self._lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(line)
