"""Alert output sinks (stdout, JSONL file, webhook)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from pathlib import Path
from typing import Any, Optional

import httpx2

logger = logging.getLogger(__name__)


def emit_alert(
    record: dict[str, Any],
    *,
    sink_mode: str,
    jsonl_path: Optional[Path] = None,
    webhook_url: Optional[str] = None,
    webhook_secret: Optional[str] = None,
) -> None:
    line = json.dumps(record, sort_keys=True)
    if sink_mode == "stdout":
        print(line, flush=True)
        return

    if sink_mode == "jsonl":
        if jsonl_path is None:
            raise ValueError("sink_jsonl_path is required for sink_mode=jsonl")
        jsonl_path.parent.mkdir(parents=True, exist_ok=True)
        with jsonl_path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
        return

    if sink_mode == "webhook":
        if not webhook_url:
            raise ValueError("webhook_url is required for sink_mode=webhook")
        body = line.encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if webhook_secret:
            sig = hmac.new(webhook_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
            headers["X-Rekha-Signature"] = f"sha256={sig}"
        resp = httpx2.post(webhook_url, content=body, headers=headers, timeout=10.0)
        resp.raise_for_status()
        return

    raise ValueError(f"Unsupported sink_mode: {sink_mode!r}")
