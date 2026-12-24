"""CLI entrypoint for rekha-tenant-client."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Any, Optional

from tenant_client.api_shortcut import fetch_alerts_with_presigned_urls
from tenant_client.config import TenantClientSettings
from tenant_client.s3_consumer import AlertBucketConsumer
from tenant_client.sinks import emit_alert
from tenant_client.state import CursorState

logger = logging.getLogger("tenant_client.main")


def _create_s3_client(settings: TenantClientSettings) -> Any:
    import boto3

    kwargs: dict[str, Any] = {"region_name": settings.bucket_region}
    if settings.s3_endpoint_url:
        kwargs["endpoint_url"] = settings.s3_endpoint_url
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        kwargs["aws_access_key_id"] = settings.aws_access_key_id
        kwargs["aws_secret_access_key"] = settings.aws_secret_access_key
        if settings.aws_session_token:
            kwargs["aws_session_token"] = settings.aws_session_token
    return boto3.client("s3", **kwargs)


def poll_once(
    consumer: AlertBucketConsumer,
    cursor: CursorState,
    settings: TenantClientSettings,
) -> int:
    """List commit markers, process new ones, persist cursor. Returns emitted count."""
    markers = consumer.list_commit_markers()
    emitted = 0
    for key in markers:
        if cursor.is_processed(key):
            continue
        record = consumer.process_marker(key)
        if record is None:
            continue
        emit_alert(
            record,
            sink_mode=settings.sink_mode,
            jsonl_path=settings.sink_jsonl_path,
            webhook_url=settings.webhook_url,
            webhook_secret=settings.webhook_secret,
        )
        cursor.mark_processed(key)
        cursor.save()
        emitted += 1
    return emitted


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Rekha AI Tenant Alert Consumer")
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    parser.add_argument("--once", action="store_true", help="Run a single poll and exit")
    args = parser.parse_args(argv)

    env_path = Path(args.env_file)
    settings = (
        TenantClientSettings(_env_file=str(env_path))
        if env_path.exists()
        else TenantClientSettings()
    )
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s [%(name)s] %(message)s",
    )

    if settings.use_server_api_shortcut:
        if not settings.server_api_url:
            logger.error("SERVER_API_URL is required when USE_SERVER_API_SHORTCUT=true")
            return 1
        cursor = CursorState(settings.state_file)
        cursor.load()
        while True:
            try:
                alerts = fetch_alerts_with_presigned_urls(
                    server_api_url=settings.server_api_url,
                    tenant_id=settings.expected_tenant_id,
                    api_token=settings.server_api_token,
                )
                emitted = 0
                for item in alerts:
                    alert_obj = item.get("alert") if isinstance(item, dict) else None
                    alert_id = (
                        (alert_obj or item).get("alert_id")
                        if isinstance(item, dict)
                        else None
                    )
                    dedup_key = f"api:{alert_id}" if alert_id else None
                    if dedup_key and cursor.is_processed(dedup_key):
                        continue
                    emit_alert(
                        item,
                        sink_mode=settings.sink_mode,
                        jsonl_path=settings.sink_jsonl_path,
                        webhook_url=settings.webhook_url,
                        webhook_secret=settings.webhook_secret,
                    )
                    if dedup_key:
                        cursor.mark_processed(dedup_key)
                        cursor.save()
                    emitted += 1
                if emitted:
                    logger.info("Processed %d new alert(s) via server API", emitted)
            except Exception as exc:
                logger.exception("Server API alert fetch failed: %s", exc)
                if args.once:
                    return 1
            if args.once:
                return 0
            time.sleep(settings.poll_interval_sec)

    if not settings.bucket_name:
        logger.error("BUCKET_NAME is required for S3/MinIO/GCS alert consumption")
        return 1

    s3_client = _create_s3_client(settings)
    consumer = AlertBucketConsumer(
        s3_client=s3_client,
        bucket_name=settings.bucket_name,
        expected_tenant_id=settings.expected_tenant_id,
        prefix=settings.bucket_prefix,
        download_dir=settings.download_dir,
        download_media=settings.download_media,
    )
    cursor = CursorState(settings.state_file)
    cursor.load()

    while True:
        try:
            count = poll_once(consumer, cursor, settings)
            if count:
                logger.info("Processed %d new alert(s)", count)
        except Exception as exc:
            logger.exception("Poll cycle failed: %s", exc)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(settings.poll_interval_sec)


if __name__ == "__main__":
    sys.exit(main())
