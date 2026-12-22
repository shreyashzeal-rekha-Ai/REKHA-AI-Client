"""Strict commit-marker S3/MinIO/GCS alert consumer."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional, Protocol

logger = logging.getLogger(__name__)


class S3ClientLike(Protocol):
    def get_paginator(self, operation_name: str) -> Any: ...
    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]: ...


def is_commit_marker_key(key: str) -> bool:
    """Only process *.json commit markers outside /_healthcheck/."""
    if not key.endswith(".json"):
        return False
    if "/_healthcheck/" in key or key.startswith("_healthcheck/"):
        return False
    return True


def _safe_local_path(base_dir: Path, object_key: str) -> Path:
    resolved_base = base_dir.resolve()
    candidate = (resolved_base / object_key.lstrip("/")).resolve()
    if resolved_base not in candidate.parents and candidate != resolved_base:
        raise ValueError(f"Unsafe object key path traversal rejected: {object_key!r}")
    return candidate


class AlertBucketConsumer:
    """Consumes alerts strictly after their .json commit marker appears."""

    def __init__(
        self,
        *,
        s3_client: S3ClientLike,
        bucket_name: str,
        expected_tenant_id: str,
        prefix: str = "",
        download_dir: Optional[Path] = None,
        download_media: bool = True,
    ) -> None:
        self.s3 = s3_client
        self.bucket_name = bucket_name
        self.expected_tenant_id = expected_tenant_id
        self.prefix = prefix
        self.download_dir = download_dir
        self.download_media = download_media

    def list_commit_markers(self) -> list[str]:
        paginator = self.s3.get_paginator("list_objects_v2")
        keys: list[str] = []
        kwargs: dict[str, Any] = {"Bucket": self.bucket_name}
        if self.prefix:
            kwargs["Prefix"] = self.prefix
        for page in paginator.paginate(**kwargs):
            for obj in page.get("Contents") or []:
                key = str(obj.get("Key") or "")
                if is_commit_marker_key(key):
                    keys.append(key)
        return sorted(keys)

    def fetch_json(self, key: str) -> dict[str, Any]:
        resp = self.s3.get_object(Bucket=self.bucket_name, Key=key)
        body = resp["Body"].read()
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"Alert marker {key} is not a JSON object")
        return data

    def _download_object(self, key: str) -> Path:
        assert self.download_dir is not None
        dest = _safe_local_path(self.download_dir, key)
        dest.parent.mkdir(parents=True, exist_ok=True)
        resp = self.s3.get_object(Bucket=self.bucket_name, Key=key)
        dest.write_bytes(resp["Body"].read())
        return dest

    def process_marker(self, key: str) -> Optional[dict[str, Any]]:
        """Validate commit marker and optionally download snapshot/clip.

        Returns enriched alert dict, or None if rejected (wrong tenant / media not ready).
        """
        alert = self.fetch_json(key)

        if alert.get("media_ready") is not True:
            logger.warning("Skipping marker %s: media_ready is not true", key)
            return None

        tenant_id = alert.get("tenant_id")
        if tenant_id != self.expected_tenant_id:
            logger.error(
                "Rejecting marker %s: tenant_id mismatch (got %r, expected %r)",
                key,
                tenant_id,
                self.expected_tenant_id,
            )
            return None

        local_files: dict[str, str] = {}
        if self.download_media and self.download_dir is not None:
            snapshot_key = alert.get("snapshot_key")
            if snapshot_key:
                local_files["snapshot_path"] = str(self._download_object(str(snapshot_key)))
            clip_key = alert.get("clip_key")
            if clip_key:
                local_files["clip_path"] = str(self._download_object(str(clip_key)))

        return {
            "marker_key": key,
            "alert": alert,
            "local_files": local_files,
        }
