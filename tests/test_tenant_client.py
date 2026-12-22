"""Tests for RekhaAIClient commit-marker ingestion, server proxy, and web dashboard."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient

from tenant_client.api_shortcut import (
    CameraConfigUpdate,
    ServerCameraClient,
    _build_same_origin_url,
    fetch_alerts_with_presigned_urls,
)
from tenant_client.config import TenantClientSettings
from tenant_client.main import poll_once
from tenant_client.s3_consumer import AlertBucketConsumer, is_commit_marker_key
from tenant_client.state import CursorState
from tenant_client.web import create_app


class FakePaginator:
    def __init__(self, keys: list[str]) -> None:
        self._keys = keys

    def paginate(self, **kwargs: Any) -> list[dict[str, Any]]:
        return [{"Contents": [{"Key": k} for k in self._keys]}]


class FakeS3:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = objects

    def get_paginator(self, operation_name: str) -> FakePaginator:
        assert operation_name == "list_objects_v2"
        return FakePaginator(list(self._objects.keys()))

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        return {"Body": io.BytesIO(self._objects[Key])}


def test_commit_marker_filter() -> None:
    assert is_commit_marker_key("2026-12-22/cam_a1/alert1.json")
    assert not is_commit_marker_key("2026-12-22/cam_a1/alert1.jpg")
    assert not is_commit_marker_key("2026-12-22/cam_a1/alert1.mp4")
    assert not is_commit_marker_key("tenant_a/_healthcheck/probe.json")
    assert not is_commit_marker_key("_healthcheck/probe.json")


def test_poll_once_respects_commit_marker_tenant_and_idempotency(tmp_path: Path) -> None:
    objects = {
        "2026-12-22/cam_a1/a_pending.jpg": b"jpeg-no-marker-yet",
        "2026-12-22/cam_a1/a_ready.jpg": b"jpeg-bytes",
        "2026-12-22/cam_a1/a_ready.mp4": b"mp4-bytes",
        "2026-12-22/cam_a1/a_ready.json": json.dumps(
            {
                "alert_id": "a_ready",
                "tenant_id": "tenant_a",
                "media_ready": True,
                "snapshot_key": "2026-12-22/cam_a1/a_ready.jpg",
                "clip_key": "2026-12-22/cam_a1/a_ready.mp4",
            }
        ).encode(),
        "2026-12-22/cam_a1/a_not_ready.json": json.dumps(
            {"alert_id": "a_not_ready", "tenant_id": "tenant_a", "media_ready": False}
        ).encode(),
        "2026-12-22/cam_a1/a_wrong_tenant.json": json.dumps(
            {"alert_id": "a_wrong_tenant", "tenant_id": "tenant_b", "media_ready": True}
        ).encode(),
        "tenant_a/_healthcheck/hc.json": json.dumps(
            {"tenant_id": "tenant_a", "media_ready": True}
        ).encode(),
    }

    s3 = FakeS3(objects)
    consumer = AlertBucketConsumer(
        s3_client=s3,
        bucket_name="bucket-a",
        expected_tenant_id="tenant_a",
        download_dir=tmp_path / "dl",
        download_media=True,
    )
    cursor = CursorState(tmp_path / "cursor.json")
    jsonl_path = tmp_path / "alerts.jsonl"
    settings = TenantClientSettings(
        _env_file=None,
        expected_tenant_id="tenant_a",
        bucket_name="bucket-a",
        sink_mode="jsonl",
        sink_jsonl_path=jsonl_path,
    )

    assert poll_once(consumer, cursor, settings) == 1
    lines = jsonl_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert rec["alert"]["alert_id"] == "a_ready"
    assert Path(rec["local_files"]["snapshot_path"]).read_bytes() == b"jpeg-bytes"
    assert Path(rec["local_files"]["clip_path"]).read_bytes() == b"mp4-bytes"

    # Re-polling emits zero duplicates
    assert poll_once(consumer, cursor, settings) == 0


def test_same_origin_url_guard_rejects_traversal() -> None:
    url = _build_same_origin_url(
        "https://api.example.com",
        "/api/cameras/{cam_id}/snapshot",
        cam_id="cam_a1",
    )
    assert url == "https://api.example.com/api/cameras/cam_a1/snapshot"

    with pytest.raises(ValueError, match="Unsafe stream_path"):
        _build_same_origin_url(
            "https://api.example.com",
            "/preview/{stream_path}",
            stream_path="tenant_a/../secret",
        )


def test_web_dashboard_alerts_media_and_camera_proxy(tmp_path: Path) -> None:
    saved_updates: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        assert request.headers.get("Authorization") == "Bearer secret_tenant_tok"
        if request.url.path == "/api/cameras":
            return httpx2.Response(
                200,
                json={
                    "cameras": [
                        {
                            "cam_id": "cam_a1",
                            "stream_path": "tenant_a/dev_1/cam_a1",
                            "mode": "relay",
                            "fps_target": 5,
                            "active": True,
                            "config_version": 1,
                            "enabled_features": ["intrusion"],
                            "zones_json": {"zones": []},
                        }
                    ]
                },
            )
        if request.url.path == "/api/cameras/cam_a1/snapshot":
            return httpx2.Response(200, content=b"\xff\xd8fakejpeg", headers={"content-type": "image/jpeg"})
        if request.url.path == "/api/cameras/cam_a1" and request.method == "PATCH":
            saved_updates.append(json.loads(request.content.decode()))
            return httpx2.Response(200, json={"ok": True, "config_version": 2})
        return httpx2.Response(404)

    s3 = FakeS3(
        {
            "2026-12-22/cam_a1/a1.jpg": b"snap-bytes",
            "2026-12-22/cam_a1/a1.json": json.dumps(
                {
                    "alert_id": "a1",
                    "cam_id": "cam_a1",
                    "tenant_id": "tenant_a",
                    "media_ready": True,
                    "snapshot_key": "2026-12-22/cam_a1/a1.jpg",
                }
            ).encode(),
        }
    )

    settings = TenantClientSettings(
        _env_file=None,
        expected_tenant_id="tenant_a",
        bucket_name="bucket-a",
        state_file=tmp_path / "cursor.json",
        download_dir=tmp_path / "dl",
        sink_mode="jsonl",
        sink_jsonl_path=tmp_path / "alerts.jsonl",
        server_api_url="https://api.example.com",
        server_api_token="secret_tenant_tok",
        server_cameras_path="/api/cameras",
        server_camera_update_path_template="/api/cameras/{cam_id}",
        server_camera_update_method="PATCH",
        server_snapshot_path_template="/api/cameras/{cam_id}/snapshot",
        server_stream_url_template="https://ingest.example.com:8888/{stream_path}/index.m3u8",
    )
    cam_client = ServerCameraClient(
        server_api_url=settings.server_api_url,
        tenant_id=settings.expected_tenant_id,
        api_token=settings.server_api_token,
        cameras_path=settings.server_cameras_path,
        camera_update_path_template=settings.server_camera_update_path_template,
        camera_update_method=settings.server_camera_update_method,
        snapshot_path_template=settings.server_snapshot_path_template,
        stream_url_template=settings.server_stream_url_template,
        transport=httpx2.MockTransport(handler),
    )

    app = create_app(settings, camera_client=cam_client, s3_client=s3)
    client = TestClient(app)

    # Dashboard HTML & status (never leaks SERVER_API_TOKEN)
    assert client.get("/").status_code == 200
    status = client.get("/api/ui/status").json()
    assert status["bucket_configured"] is True
    assert status["camera_api_configured"] is True
    assert "secret_tenant_tok" not in json.dumps(status)

    # Poll bucket -> fetch alerts -> serve snapshot -> reject path traversal
    assert client.post("/api/ui/alerts/poll").json() == {"ok": True, "processed": 1}
    alerts_resp = client.get("/api/ui/alerts").json()
    assert alerts_resp["count"] == 1
    snap_url = alerts_resp["alerts"][0]["media_urls"]["snapshot_url"]
    assert client.get(snap_url).content == b"snap-bytes"
    assert client.get("/api/ui/media", params={"path": "../../etc/passwd"}).status_code == 403

    # Cameras, snapshot proxy, and config update
    cams_resp = client.get("/api/ui/cameras").json()
    assert cams_resp["configured"] is True
    assert cams_resp["cameras"][0]["preview_stream_url"] == (
        "https://ingest.example.com:8888/tenant_a/dev_1/cam_a1/index.m3u8"
    )
    snap_proxy = client.get("/api/ui/cameras/cam_a1/snapshot")
    assert snap_proxy.status_code == 200
    assert snap_proxy.content == b"\xff\xd8fakejpeg"

    update_body = {
        "enabled_features": ["intrusion", "fire_smoke"],
        "zones_json": {
            "zones": [
                {
                    "id": "z1",
                    "name": "Gate",
                    "type": "intrusion",
                    "points": [{"x": 0.1, "y": 0.1}, {"x": 0.9, "y": 0.1}, {"x": 0.9, "y": 0.9}],
                }
            ]
        },
        "mode": "relay",
        "fps_target": 8,
        "active": True,
    }
    save_resp = client.put("/api/ui/cameras/cam_a1/config", json=update_body)
    assert save_resp.status_code == 200
    assert saved_updates == [update_body]


def test_web_dashboard_cameras_unconfigured_is_graceful(tmp_path: Path) -> None:
    settings = TenantClientSettings(
        _env_file=None,
        expected_tenant_id="tenant_a",
        state_file=tmp_path / "cursor.json",
        download_dir=tmp_path / "dl",
        sink_jsonl_path=tmp_path / "alerts.jsonl",
    )
    client = TestClient(create_app(settings))
    resp = client.get("/api/ui/cameras")
    assert resp.status_code == 200
    assert resp.json()["configured"] is False
    assert resp.json()["cameras"] == []
    assert client.put("/api/ui/cameras/cam_a1/config", json={"enabled_features": []}).status_code == 503


def test_openapi_auto_discovery_and_env_override(tmp_path: Path) -> None:
    saved: list[tuple[str, str, dict[str, Any]]] = []
    openapi_spec = {
        "paths": {
            "/api/edge/pair": {"post": {}},
            "/api/edge/heartbeat": {"post": {}},
            "/api/admin/cameras": {"get": {}},
            "/api/v1/cameras": {"get": {}},
            "/api/v1/cameras/{camera_id}/config": {"put": {}},
            "/api/v1/cameras/{camera_id}/snapshot": {"get": {}},
            "/api/alerts": {"get": {}},
        }
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/openapi.json":
            return httpx2.Response(200, json=openapi_spec)
        if request.url.path == "/api/v1/cameras":
            return httpx2.Response(
                200,
                json={"cameras": [{"cam_id": "cam_1", "stream_path": "tenant_a/dev_1/cam_1"}]},
            )
        if request.url.path == "/api/v1/cameras/cam_1/snapshot":
            return httpx2.Response(200, content=b"\xff\xd8snap", headers={"content-type": "image/jpeg"})
        if request.url.path == "/api/v1/cameras/cam_1/config" and request.method == "PUT":
            saved.append((request.method, request.url.path, json.loads(request.content.decode())))
            return httpx2.Response(200, json={"ok": True})
        return httpx2.Response(404)

    settings = TenantClientSettings(
        _env_file=None,
        expected_tenant_id="tenant_a",
        state_file=tmp_path / "cursor.json",
        download_dir=tmp_path / "dl",
        sink_jsonl_path=tmp_path / "alerts.jsonl",
        server_api_url="https://api.example.com",
        server_api_token="tok",
        server_auto_discover=True,
        # Leave camera route fields blank -> auto-discover from /openapi.json!
        server_stream_url_template="https://stream.example.com/{stream_path}/index.m3u8",
    )
    app = create_app(settings, api_transport=httpx2.MockTransport(handler))
    client = TestClient(app)

    status = client.get("/api/ui/status").json()
    assert status["camera_api_configured"] is True
    assert status["camera_update_configured"] is True
    assert status["snapshot_proxy_configured"] is True
    assert status["discovery"]["source"] == "env+openapi"
    assert status["discovery"]["cameras_path"] == "/api/v1/cameras"
    assert status["discovery"]["camera_update_path_template"] == "/api/v1/cameras/{camera_id}/config"
    assert status["discovery"]["camera_update_method"] == "PUT"
    assert status["discovery"]["snapshot_path_template"] == "/api/v1/cameras/{camera_id}/snapshot"

    cams = client.get("/api/ui/cameras").json()["cameras"]
    assert cams[0]["preview_stream_url"] == "https://stream.example.com/tenant_a/dev_1/cam_1/index.m3u8"
    assert client.get("/api/ui/cameras/cam_1/snapshot").content == b"\xff\xd8snap"
    assert client.put("/api/ui/cameras/cam_1/config", json={"enabled_features": ["intrusion"]}).status_code == 200
    assert saved[0][0] == "PUT"
    assert saved[0][1] == "/api/v1/cameras/cam_1/config"


def test_manifest_discovery_and_404_rediscovery() -> None:
    version = {"v": 1}

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/.well-known/rekha-client.json":
            if version["v"] == 1:
                return httpx2.Response(
                    200,
                    json={
                        "cameras_path": "/api/old/cameras",
                        "camera_update_path_template": "/api/old/cameras/{cam_id}",
                        "camera_update_method": "PATCH",
                        "snapshot_path_template": "/api/old/cameras/{cam_id}/snapshot",
                        "stream_url_template": "https://hls.example.com/{stream_path}/index.m3u8",
                    },
                )
            return httpx2.Response(
                200,
                json={
                    "cameras_path": "/api/v2/cameras",
                    "camera_update_path_template": "/api/v2/cameras/{cam_id}",
                    "camera_update_method": "PATCH",
                },
            )
        if request.url.path == "/api/old/cameras":
            if version["v"] == 1:
                return httpx2.Response(200, json=[{"cam_id": "c1", "stream_path": "t/d/c1"}])
            return httpx2.Response(404)
        if request.url.path == "/api/v2/cameras":
            return httpx2.Response(200, json=[{"cam_id": "c2", "stream_path": "t/d/c2"}])
        return httpx2.Response(404)

    cam_client = ServerCameraClient(
        server_api_url="https://api.example.com",
        tenant_id="t",
        auto_discover=True,
        transport=httpx2.MockTransport(handler),
    )
    assert cam_client.list_cameras()[0]["cam_id"] == "c1"
    # Server upgrades route -> old path returns 404 -> client automatically re-discovers & retries
    version["v"] = 2
    assert cam_client.list_cameras()[0]["cam_id"] == "c2"


def test_server_contract_rules_patch_snapshot_features_and_tokens(tmp_path: Path) -> None:
    seen_requests: list[httpx2.Request] = []
    snap_state = {"mode": "offline"}

    openapi_spec = {
        "paths": {
            "/api/cameras": {"get": {}},
            "/api/cameras/{cam_id}/config": {"patch": {}},
            "/api/cameras/{cam_id}/snapshot": {"get": {}},
            "/api/features": {"get": {}},
            "/api/alerts": {"get": {}},
        }
    }

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen_requests.append(request)
        if request.url.path == "/openapi.json":
            return httpx2.Response(200, json=openapi_spec)
        if request.url.path == "/api/features":
            return httpx2.Response(200, json={"features": ["intrusion", "fire_smoke", "tampering"]})
        if request.url.path == "/api/cameras/cam_1/snapshot":
            if request.url.params.get("device_id") != "dev_9":
                return httpx2.Response(409, json={"detail": "ambiguous camera"})
            if snap_state["mode"] == "offline":
                return httpx2.Response(503, json={"detail": "stream offline"})
            return httpx2.Response(
                200,
                content=b"\xff\xd8frame",
                headers={"content-type": "image/jpeg", "x-snapshot-source": "ai_worker"},
            )
        if request.url.path == "/api/cameras/cam_1/config" and request.method == "PATCH":
            if request.url.params.get("device_id") != "dev_9":
                return httpx2.Response(409, json={"detail": "ambiguous camera"})
            body = json.loads(request.content.decode())
            assert body != {}
            assert all(v is not None for v in body.values())
            return httpx2.Response(200, json={"ok": True, "config_version": 3})
        if request.url.path == "/api/alerts":
            # With rkt_... token, client must NOT send ?tenant_id=
            assert "tenant_id" not in request.url.params
            assert request.url.params.get("include_urls") == "true"
            return httpx2.Response(200, json=[{"alert_id": "al_1"}])
        return httpx2.Response(404)

    transport = httpx2.MockTransport(handler)
    settings = TenantClientSettings(
        _env_file=None,
        expected_tenant_id="tenant_a",
        state_file=tmp_path / "cursor.json",
        download_dir=tmp_path / "dl",
        sink_jsonl_path=tmp_path / "alerts.jsonl",
        server_api_url="https://api.example.com",
        server_api_token="rkt_tenant_token",
    )
    app = create_app(settings, api_transport=transport)
    client = TestClient(app)

    # Features fetched dynamically from /api/features
    feats = client.get("/api/ui/features").json()
    assert feats == {"source": "server", "features": ["intrusion", "fire_smoke", "tampering"]}

    # Duplicate cam_id without device_id -> 409 Conflict
    assert client.get("/api/ui/cameras/cam_1/snapshot").status_code == 409
    assert client.put("/api/ui/cameras/cam_1/config", json={"fps_target": 10}).status_code == 409

    # Offline camera -> structured 503 waiting_for_stream
    offline = client.get("/api/ui/cameras/cam_1/snapshot", params={"device_id": "dev_9"})
    assert offline.status_code == 503
    assert offline.json()["status"] == "waiting_for_stream"

    # Live camera -> forwards X-Snapshot-Source header
    snap_state["mode"] = "online"
    live = client.get("/api/ui/cameras/cam_1/snapshot", params={"device_id": "dev_9"})
    assert live.status_code == 200
    assert live.headers["x-snapshot-source"] == "ai_worker"

    # Empty PATCH rejected locally before hitting server; nulls stripped; fps_target bounded 1..30
    assert client.put("/api/ui/cameras/cam_1/config?device_id=dev_9", json={}).status_code == 400
    assert client.put("/api/ui/cameras/cam_1/config?device_id=dev_9", json={"fps_target": 31}).status_code == 422
    assert (
        client.put(
            "/api/ui/cameras/cam_1/config?device_id=dev_9",
            json={"mode": "hybrid_edge_ai", "fps_target": 15, "enabled_features": None},
        ).status_code
        == 200
    )

    # Alerts with rkt_... token omits ?tenant_id=
    alerts = fetch_alerts_with_presigned_urls(
        server_api_url="https://api.example.com",
        tenant_id="tenant_a",
        api_token="rkt_tenant_token",
        transport=transport,
    )
    assert alerts == [{"alert_id": "al_1"}]

    # Token type warning if edge rkd_... token is mistakenly pasted
    bad_settings = settings.model_copy(update={"server_api_token": "rkd_wrong_edge_tok"})
    bad_client = TestClient(create_app(bad_settings, api_transport=transport))
    assert "rkd_" in (bad_client.get("/api/ui/status").json()["token_warning"] or "")

    # Direct Pydantic validation check for CameraConfigUpdate
    with pytest.raises(ValueError, match="cannot be empty"):
        CameraConfigUpdate().to_patch_body()

