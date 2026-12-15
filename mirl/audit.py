"""Append-only audit log (JSONL) with rotation and mandatory redaction."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

from .util import now_iso, redact_obj


class AuditLog:
    def __init__(self, path: str | Path, max_bytes: int = 8_000_000):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.max_bytes = int(max_bytes)
        self._lock = threading.Lock()

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.exists() and self.path.stat().st_size > self.max_bytes:
                stamp = time.strftime("%Y%m%dT%H%M%S")
                self.path.rename(self.path.with_suffix(f".{stamp}.jsonl"))
        except OSError:
            pass

    def write(self, event: str, **fields: Any) -> None:
        record = {"ts": now_iso(), "event": event}
        record.update(redact_obj(fields))
        line = json.dumps(record, sort_keys=True, default=str)
        with self._lock:
            self._rotate_if_needed()
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())

    def tail(self, n: int = 50) -> list[dict]:
        if not self.path.exists():
            return []
        with open(self.path, "r", encoding="utf-8") as fh:
            lines = fh.readlines()[-n:]
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out
