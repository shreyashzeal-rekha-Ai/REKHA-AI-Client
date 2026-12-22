"""Atomic idempotent cursor state for processed alert commit markers."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


class CursorState:
    """Tracks processed alert JSON keys so alerts are emitted exactly once."""

    def __init__(self, path: Path, max_keys: int = 10000) -> None:
        self.path = path
        self.max_keys = max_keys
        self._processed: dict[str, str] = {}
        self.last_seen_key: str = ""

    def load(self) -> None:
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.last_seen_key = str(data.get("last_seen_key") or "")
        items = data.get("processed_keys") or []
        self._processed = {str(k): "1" for k in items}

    def is_processed(self, key: str) -> bool:
        return key in self._processed

    def mark_processed(self, key: str) -> None:
        self._processed[key] = "1"
        if key > self.last_seen_key:
            self.last_seen_key = key
        # Trim oldest inserted entries if state grows very large
        while len(self._processed) > self.max_keys:
            oldest = next(iter(self._processed))
            del self._processed[oldest]

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {
                "last_seen_key": self.last_seen_key,
                "processed_keys": list(self._processed.keys()),
            },
            indent=2,
        ).encode("utf-8")
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".cursor.", suffix=".tmp")
        try:
            try:
                os.fchmod(fd, 0o600)
            except (AttributeError, OSError):
                pass
            with os.fdopen(fd, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
