"""Local web dashboard backend for RekhaAIClient (Alerts Viewer + Zone/Feature Editor)."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import mimetypes
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlencode

import httpx2
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from tenant_client.api_shortcut import (
    CameraConfigUpdate,
    ServerCameraClient,
    ServerNotConfiguredError,
    WriteOnlyTenantError,
    fetch_alerts_with_presigned_urls,
)
from tenant_client.config import TenantClientSettings
from tenant_client.main import _create_s3_client, poll_once
from tenant_client.s3_consumer import AlertBucketConsumer
from tenant_client.state import CursorState

logger = logging.getLogger("tenant_client.web")

STATIC_DIR = Path(__file__).resolve().parent / "static"
FALLBACK_FEATURES = ["intrusion", "crowd", "footfall", "fire_smoke", "tampering", "loitering"]


def _resolve_media_path(download_dir: Path, raw_path: str) -> Path:
    base = download_dir.resolve()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = (base / candidate).resolve()
    else:
        candidate = candidate.resolve()
    if base not in candidate.parents:
        raise HTTPException(status_code=403, detail="Media path outside DOWNLOAD_DIR")
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")
    return candidate


def _extract_http_detail(exc: httpx2.HTTPStatusError) -> str:
    try:
        data = exc.response.json()
        if isinstance(data, dict) and data.get("detail"):
            return str(data["detail"])
    except ValueError:
        pass
    return exc.response.text[:300] or str(exc)


def _token_warning(token: Optional[str]) -> Optional[str]:
    if not token:
        return None
    if token.startswith("rkd_"):
        return (
            "SERVER_API_TOKEN starts with 'rkd_' (an edge device token). "
            "Use a tenant API token ('rkt_...') for /api/cameras and /api/alerts."
        )
    return None


def _load_local_jsonl_alerts(
    settings: TenantClientSettings,
    limit: int = 200,
    cam_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    path = settings.sink_jsonl_path
    if not path.exists():
        return []
    records: list[dict[str, Any]] = []
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if not isinstance(item, dict):
            continue
        if cam_id and str((item.get("alert") or item).get("cam_id") or "") != cam_id:
            continue
        records.append(_attach_media_urls(settings, item))
        if len(records) >= limit:
            break
    return records


def _attach_media_urls(settings: TenantClientSettings, record: dict[str, Any]) -> dict[str, Any]:
    out = dict(record)
    local_files = out.get("local_files") or {}
    media_urls: dict[str, str] = {}
    base = settings.download_dir.resolve()
    for field, url_key in (("snapshot_path", "snapshot_url"), ("clip_path", "clip_url")):
        raw = local_files.get(field)
        if not raw:
            continue
        try:
            rel = Path(raw).resolve().relative_to(base)
            media_urls[url_key] = f"/api/ui/media?{urlencode({'path': str(rel)})}"
        except ValueError:
            continue
    if media_urls:
        out["media_urls"] = media_urls
    return out


def create_app(
    settings: TenantClientSettings,
    *,
    camera_client: Optional[ServerCameraClient] = None,
    s3_client: Optional[Any] = None,
    api_transport: Optional[httpx2.BaseTransport] = None,
) -> FastAPI:
    cam_client = camera_client or ServerCameraClient(
        server_api_url=settings.server_api_url,
        tenant_id=settings.expected_tenant_id,
        api_token=settings.server_api_token,
        cameras_path=settings.server_cameras_path,
        camera_update_path_template=settings.server_camera_update_path_template,
        camera_update_method=settings.server_camera_update_method,
        snapshot_path_template=settings.server_snapshot_path_template,
        features_path=settings.server_features_path,
        stream_url_template=settings.server_stream_url_template,
        auto_discover=settings.server_auto_discover,
        discovery_ttl_sec=settings.server_discovery_ttl_sec,
        snapshot_timeout_sec=settings.snapshot_timeout_sec,
        transport=api_transport,
    )

    def _run_bucket_poll() -> int:
        if not settings.bucket_name:
            raise ValueError("BUCKET_NAME is not configured")
        client = s3_client if s3_client is not None else _create_s3_client(settings)
        consumer = AlertBucketConsumer(
            s3_client=client,
            bucket_name=settings.bucket_name,
            expected_tenant_id=settings.expected_tenant_id,
            prefix=settings.bucket_prefix,
            download_dir=settings.download_dir,
            download_media=settings.download_media,
        )
        cursor = CursorState(settings.state_file)
        cursor.load()
        return poll_once(consumer, cursor, settings)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop_event = asyncio.Event()
        poll_task: Optional[asyncio.Task[None]] = None

        async def _bg_poller() -> None:
            while not stop_event.is_set():
                try:
                    await asyncio.to_thread(_run_bucket_poll)
                except Exception as exc:
                    logger.warning("Background bucket poll failed: %s", exc)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=settings.poll_interval_sec)
                except asyncio.TimeoutError:
                    pass

        if settings.web_background_poll and settings.bucket_name:
            poll_task = asyncio.create_task(_bg_poller())
        try:
            yield
        finally:
            stop_event.set()
            if poll_task:
                poll_task.cancel()
                try:
                    await poll_task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title="RekhaAIClient Dashboard", lifespan=lifespan)

    @app.get("/api/ui/status")
    def status() -> dict[str, Any]:
        routes = cam_client.discover_routes(force=False)
        return {
            "expected_tenant_id": settings.expected_tenant_id,
            "bucket_configured": bool(settings.bucket_name),
            "bucket_name": settings.bucket_name or None,
            "use_server_api_shortcut": settings.use_server_api_shortcut,
            "server_api_configured": bool(settings.server_api_url),
            "auto_discover_enabled": settings.server_auto_discover,
            "token_warning": _token_warning(settings.server_api_token),
            "camera_api_configured": bool(routes.cameras_path),
            "camera_update_configured": bool(routes.camera_update_path_template),
            "snapshot_proxy_configured": bool(routes.snapshot_path_template),
            "features_api_configured": bool(routes.features_path),
            "stream_template_configured": bool(routes.stream_url_template),
            "discovery": routes.model_dump(mode="json"),
            "sink_jsonl_exists": settings.sink_jsonl_path.exists(),
        }

    @app.post("/api/ui/server/discover")
    def rediscover_server_routes() -> dict[str, Any]:
        routes = cam_client.discover_routes(force=True)
        return {"ok": True, "discovery": routes.model_dump(mode="json")}

    @app.get("/api/ui/features")
    def list_features() -> dict[str, Any]:
        try:
            features = cam_client.list_features()
            if features:
                return {"source": "server", "features": features}
        except (ServerNotConfiguredError, httpx2.HTTPError) as exc:
            logger.debug("Falling back to default feature catalog: %s", exc)
        return {"source": "fallback", "features": list(FALLBACK_FEATURES)}

    @app.get("/api/ui/alerts")
    def list_alerts(
        cam_id: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
        source: str = Query(default="auto"),
    ) -> dict[str, Any]:
        alerts: list[dict[str, Any]] = []
        used_source = "local_jsonl"

        if source == "server" or (source == "auto" and settings.use_server_api_shortcut and settings.server_api_url):
            used_source = "server_api"
            try:
                discovered_alerts_path = cam_client.discover_routes(force=False).alerts_path or "/api/alerts"
                raw_alerts = fetch_alerts_with_presigned_urls(
                    server_api_url=settings.server_api_url or "",
                    tenant_id=settings.expected_tenant_id,
                    api_token=settings.server_api_token,
                    alerts_path=discovered_alerts_path,
                    transport=api_transport,
                )
                alerts = [
                    item if "alert" in item else {"alert": item, "media_urls": {}}
                    for item in raw_alerts
                    if isinstance(item, dict)
                ]
                if cam_id:
                    alerts = [
                        rec
                        for rec in alerts
                        if str((rec.get("alert") or rec).get("cam_id") or "") == cam_id
                    ]
                alerts = alerts[:limit]
            except WriteOnlyTenantError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except httpx2.HTTPError as exc:
                raise HTTPException(status_code=502, detail=f"Server alert fetch failed: {exc}") from exc
        else:
            alerts = _load_local_jsonl_alerts(settings, limit=limit, cam_id=cam_id)

        return {"source": used_source, "count": len(alerts), "alerts": alerts}

    @app.post("/api/ui/alerts/poll")
    def trigger_poll() -> dict[str, Any]:
        if not settings.bucket_name:
            raise HTTPException(
                status_code=400,
                detail="BUCKET_NAME is not set in .env; configure read-only S3/MinIO/GCS credentials to poll.",
            )
        try:
            count = _run_bucket_poll()
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Bucket poll failed: {exc}") from exc
        return {"ok": True, "processed": count}

    @app.get("/api/ui/media")
    def get_media(path: str = Query(...)) -> FileResponse:
        target = _resolve_media_path(settings.download_dir, path)
        mime, _ = mimetypes.guess_type(str(target))
        return FileResponse(target, media_type=mime or "application/octet-stream")

    @app.get("/api/ui/cameras")
    def list_cameras() -> dict[str, Any]:
        try:
            cameras = cam_client.list_cameras()
        except ServerNotConfiguredError as exc:
            return {"configured": False, "detail": str(exc), "cameras": []}
        except httpx2.HTTPStatusError as exc:
            code = exc.response.status_code
            detail = _extract_http_detail(exc)
            if code in (401, 403):
                raise HTTPException(
                    status_code=code,
                    detail=f"Auth rejected ({code}): {detail}. Ensure SERVER_API_TOKEN is a tenant 'rkt_...' token.",
                ) from exc
            raise HTTPException(status_code=502, detail=f"Failed to fetch cameras: {detail}") from exc
        except httpx2.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Failed to fetch cameras from RekhaAIServer: {exc}") from exc
        return {"configured": True, "cameras": cameras}

    @app.get("/api/ui/cameras/{cam_id}/snapshot")
    def camera_snapshot(
        cam_id: str,
        device_id: Optional[str] = Query(default=None),
        stream_path: str = Query(default=""),
    ) -> Response:
        try:
            snap = cam_client.fetch_snapshot(cam_id, device_id=device_id, stream_path=stream_path)
        except ServerNotConfiguredError as exc:
            return JSONResponse(
                status_code=503,
                content={"status": "not_configured", "detail": str(exc)},
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except httpx2.HTTPStatusError as exc:
            code = exc.response.status_code
            detail = _extract_http_detail(exc)
            if code == 503:
                return JSONResponse(
                    status_code=503,
                    content={
                        "status": "waiting_for_stream",
                        "detail": detail or "Camera is offline or still connecting.",
                    },
                )
            if code == 409:
                return JSONResponse(
                    status_code=409,
                    content={
                        "status": "ambiguous_camera",
                        "detail": (
                            f"Multiple devices share cam_id '{cam_id}'. "
                            "Select or specify Device ID (?device_id=...) and try again."
                        ),
                    },
                )
            if code in (401, 403, 404):
                raise HTTPException(status_code=code, detail=detail) from exc
            raise HTTPException(status_code=502, detail=f"Snapshot fetch failed: {detail}") from exc
        except httpx2.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Snapshot fetch failed: {exc}") from exc

        headers = {"Cache-Control": "no-store"}
        if snap.source:
            headers["X-Snapshot-Source"] = snap.source
        return Response(content=snap.content, media_type=snap.content_type, headers=headers)

    @app.put("/api/ui/cameras/{cam_id}/config")
    def save_camera_config(
        cam_id: str,
        payload: CameraConfigUpdate,
        device_id: Optional[str] = Query(default=None),
        stream_path: str = Query(default=""),
    ) -> dict[str, Any]:
        try:
            result = cam_client.update_camera_config(
                cam_id,
                payload,
                device_id=device_id,
                stream_path=stream_path,
            )
        except ServerNotConfiguredError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except httpx2.HTTPStatusError as exc:
            code = exc.response.status_code
            detail = _extract_http_detail(exc)
            if code == 409:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Multiple devices share cam_id '{cam_id}'. "
                        "Select or specify Device ID (?device_id=...) and try again."
                    ),
                ) from exc
            if code in (401, 403, 404, 422):
                raise HTTPException(status_code=code, detail=detail) from exc
            raise HTTPException(status_code=502, detail=f"Failed to save camera config: {detail}") from exc
        except httpx2.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Failed to save camera config: {exc}") from exc
        return {"ok": True, "server_response": result}

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(STATIC_DIR / "index.html")

    return app


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="RekhaAIClient Web Dashboard")
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    parser.add_argument("--host", default=None, help="Override WEB_HOST")
    parser.add_argument("--port", type=int, default=None, help="Override WEB_PORT")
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
    app = create_app(settings)
    uvicorn.run(
        app,
        host=args.host or settings.web_host,
        port=args.port or settings.web_port,
        log_level=settings.log_level.lower(),
    )


if __name__ == "__main__":
    main()
