"""RekhaAIServer client helpers for alerts, features, cameras, snapshots, and config updates.

Client apps ALWAYS talk to RekhaAIServer / MediaMTX for live previews, zones, and
feature toggles — NEVER directly to an edge device's inbound ports.

Credential separation on RekhaAIServer:
  - X-Admin-Key          -> admin routes only (401 on /api/cameras)
  - rkt_... (Bearer)     -> SERVER_API_TOKEN for tenant client routes
  - rkd_... (Bearer)     -> edge devices only (heartbeat / MediaMTX publish)
"""

from __future__ import annotations

import logging
from typing import Any, Literal, Optional
from urllib.parse import quote, urlparse

import httpx2
from pydantic import BaseModel, Field

from tenant_client.discovery import DiscoveredRoutes, ServerRouteDiscovery

logger = logging.getLogger(__name__)

CLIENT_USER_AGENT = "rekha-client/1.0"
VALID_CAMERA_MODES = ("relay", "motion_gate", "hybrid_edge_ai")


class WriteOnlyTenantError(Exception):
    """Raised when server returns 403 because tenant is configured write_only."""


class ServerNotConfiguredError(Exception):
    """Raised when required RekhaAIServer route settings are not configured or discoverable."""


class CameraConfigUpdate(BaseModel):
    """Strict PATCH payload matching RekhaAIServer rules.

    - Empty body {} is rejected with 422 by the server.
    - Null values for optional fields are rejected with 422 (omit unset fields).
    - mode must be 'relay', 'motion_gate', or 'hybrid_edge_ai'.
    - fps_target must be 1..30.
    """

    enabled_features: Optional[list[str]] = None
    zones_json: Optional[dict[str, Any]] = None
    mode: Optional[Literal["relay", "motion_gate", "hybrid_edge_ai"]] = None
    fps_target: Optional[int] = Field(default=None, ge=1, le=30)
    active: Optional[bool] = None

    def to_patch_body(self) -> dict[str, Any]:
        body = self.model_dump(mode="json", exclude_none=True)
        if not body:
            raise ValueError("Camera config update body cannot be empty (server returns 422).")
        return body


class SnapshotResult:
    """Decoded snapshot bytes plus debug metadata (e.g. X-Snapshot-Source)."""

    def __init__(self, content: bytes, content_type: str, source: Optional[str] = None) -> None:
        self.content = content
        self.content_type = content_type
        self.source = source


def _auth_headers(api_token: Optional[str]) -> dict[str, str]:
    headers = {"User-Agent": CLIENT_USER_AGENT}
    if api_token:
        headers["Authorization"] = f"Bearer {api_token}"
    return headers


def _build_same_origin_url(base_url: str, path_template: str, **params: str) -> str:
    """Resolve a path template strictly on the configured server_api_url origin."""
    base = base_url.rstrip("/")
    parsed_base = urlparse(base)
    if parsed_base.scheme not in {"http", "https"} or not parsed_base.netloc:
        raise ValueError(f"Invalid SERVER_API_URL: {base_url!r}")

    if not path_template.startswith("/"):
        raise ValueError(f"Server route template must start with '/': {path_template!r}")

    safe_params: dict[str, str] = {}
    for k, v in params.items():
        if k == "stream_path":
            if ".." in v.split("/") or "?" in v or "#" in v or "\\" in v:
                raise ValueError(f"Unsafe stream_path rejected: {v!r}")
            safe_params[k] = quote(v.strip("/"), safe="/")
        else:
            safe_params[k] = quote(v, safe="")
    if "cam_id" in safe_params:
        safe_params.setdefault("camera_id", safe_params["cam_id"])
        safe_params.setdefault("id", safe_params["cam_id"])

    path = path_template.format(**safe_params)
    full_url = f"{base}{path}"
    parsed_full = urlparse(full_url)
    if (parsed_full.scheme, parsed_full.netloc) != (parsed_base.scheme, parsed_base.netloc):
        raise ValueError("Resolved URL escaped configured SERVER_API_URL origin")
    return full_url


def fetch_alerts_with_presigned_urls(
    *,
    server_api_url: str,
    tenant_id: str,
    api_token: Optional[str] = None,
    alerts_path: str = "/api/alerts",
    include_urls: bool = True,
    timeout_sec: float = 10.0,
    transport: Optional[httpx2.BaseTransport] = None,
) -> list[dict[str, Any]]:
    """Call GET /api/alerts.

    With a tenant token (rkt_...), the server enforces tenant_id from the token
    automatically — omitting ?tenant_id= avoids accidental 403 mismatches.
    ?include_urls=true returns 403 for write_only tenants by design.
    """
    url = _build_same_origin_url(server_api_url, alerts_path, tenant_id=tenant_id)
    params: dict[str, str] = {}
    if not api_token:
        params["tenant_id"] = tenant_id
    if include_urls:
        params["include_urls"] = "true"

    with httpx2.Client(
        timeout=timeout_sec,
        transport=transport,
        follow_redirects=False,
        verify=True,
    ) as client:
        resp = client.get(url, params=params, headers=_auth_headers(api_token))
    if resp.status_code == 403:
        detail = ""
        try:
            data = resp.json()
            if isinstance(data, dict):
                detail = str(data.get("detail") or "")
        except ValueError:
            detail = resp.text[:200]
        raise WriteOnlyTenantError(
            f"Server rejected alert read (403): {detail or 'write_only tenant or tenant mismatch'}. "
            "Use read-only S3/MinIO/GCS credentials for write_only tenants."
        )
    resp.raise_for_status()
    data = resp.json()
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("alerts"), list):
        return data["alerts"]
    return []


def _normalize_feature_list(raw: Any) -> list[str]:
    """Normalize GET /api/features payload into a deduplicated list of feature keys."""
    if isinstance(raw, dict):
        if "features" in raw:
            return _normalize_feature_list(raw["features"])
        return [str(k) for k in raw.keys()]
    if isinstance(raw, list):
        out: list[str] = []
        for item in raw:
            if isinstance(item, str):
                key = item.strip()
            elif isinstance(item, dict):
                key = str(item.get("key") or item.get("name") or item.get("id") or "").strip()
            else:
                key = ""
            if key and key not in out:
                out.append(key)
        return out
    return []


class ServerCameraClient:
    """Configurable + auto-discovering client for cameras, features, snapshots, and updates."""

    def __init__(
        self,
        *,
        server_api_url: Optional[str],
        tenant_id: str,
        api_token: Optional[str] = None,
        cameras_path: Optional[str] = None,
        camera_update_path_template: Optional[str] = None,
        camera_update_method: Optional[str] = None,
        snapshot_path_template: Optional[str] = None,
        features_path: Optional[str] = None,
        stream_url_template: Optional[str] = None,
        auto_discover: bool = True,
        discovery_ttl_sec: int = 300,
        discovery: Optional[ServerRouteDiscovery] = None,
        timeout_sec: float = 10.0,
        snapshot_timeout_sec: float = 15.0,
        transport: Optional[httpx2.BaseTransport] = None,
    ) -> None:
        self.server_api_url = server_api_url.rstrip("/") if server_api_url else None
        self.tenant_id = tenant_id
        self.api_token = api_token
        self.timeout_sec = timeout_sec
        # Must be >= 10s because server's ffmpeg fallback timeout is 8s
        self.snapshot_timeout_sec = max(10.0, snapshot_timeout_sec)
        self._transport = transport
        self.discovery = discovery or ServerRouteDiscovery(
            server_api_url=self.server_api_url,
            api_token=api_token,
            enabled=auto_discover,
            ttl_sec=discovery_ttl_sec,
            env_overrides={
                "cameras_path": cameras_path,
                "camera_update_path_template": camera_update_path_template,
                "camera_update_method": camera_update_method.upper() if camera_update_method else None,
                "snapshot_path_template": snapshot_path_template,
                "features_path": features_path,
                "stream_url_template": stream_url_template,
            },
            transport=transport,
        )

    def _client(self, timeout_sec: Optional[float] = None) -> httpx2.Client:
        return httpx2.Client(
            timeout=timeout_sec or self.timeout_sec,
            transport=self._transport,
            follow_redirects=False,
            verify=True,
        )

    def discover_routes(self, *, force: bool = False) -> DiscoveredRoutes:
        return self.discovery.resolve(force=force)

    def _not_configured_message(self, route_label: str, env_var: str, routes: DiscoveredRoutes) -> str:
        checked = ", ".join(routes.checked) if routes.checked else "none (auto-discovery disabled or SERVER_API_URL unset)"
        detail = f"Auto-discovery checked [{checked}] but found no {route_label} route."
        if routes.error:
            detail += f" ({routes.error})"
        return f"{detail} Expose it on RekhaAIServer or set {env_var} in .env."

    def stream_preview_url(
        self,
        cam: dict[str, Any],
        stream_url_template: Optional[str] = None,
    ) -> Optional[str]:
        tpl = stream_url_template or self.discovery.current().stream_url_template
        if not tpl:
            return None
        cam_id = str(cam.get("cam_id") or "")
        stream_path = str(cam.get("stream_path") or "")
        return tpl.format(
            tenant_id=quote(self.tenant_id, safe=""),
            cam_id=quote(cam_id, safe=""),
            camera_id=quote(cam_id, safe=""),
            id=quote(cam_id, safe=""),
            stream_path=quote(stream_path, safe="/"),
        )

    def _request_with_rediscovery(
        self,
        *,
        route_field: str,
        build_request: Any,
    ) -> httpx2.Response:
        routes = self.discovery.resolve(force=False)
        target = getattr(routes, route_field)
        if not target:
            raise ServerNotConfiguredError(route_field)
        resp: httpx2.Response = build_request(routes)
        if resp.status_code in (404, 405) and self.discovery.enabled:
            refreshed = self.discovery.resolve(force=True)
            new_target = getattr(refreshed, route_field)
            if new_target and new_target != target:
                resp = build_request(refreshed)
        return resp

    def list_cameras(self) -> list[dict[str, Any]]:
        if not self.server_api_url:
            raise ServerNotConfiguredError("Set SERVER_API_URL in .env to connect to RekhaAIServer.")
        routes = self.discovery.resolve(force=False)
        if not routes.cameras_path:
            raise ServerNotConfiguredError(
                self._not_configured_message("cameras list", "SERVER_CAMERAS_PATH", routes)
            )

        def _do(r: DiscoveredRoutes) -> httpx2.Response:
            assert r.cameras_path and self.server_api_url
            url = _build_same_origin_url(
                self.server_api_url,
                r.cameras_path,
                tenant_id=self.tenant_id,
            )
            with self._client() as client:
                # Server enforces tenant_id from rkt_... Bearer token automatically
                return client.get(url, headers=_auth_headers(self.api_token))

        resp = self._request_with_rediscovery(route_field="cameras_path", build_request=_do)
        resp.raise_for_status()
        data = resp.json()
        raw_list = data if isinstance(data, list) else (data.get("cameras") or [])
        stream_tpl = self.discovery.current().stream_url_template
        cameras: list[dict[str, Any]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            cam = dict(item)
            preview = self.stream_preview_url(cam, stream_url_template=stream_tpl)
            if preview:
                cam["preview_stream_url"] = preview
            cameras.append(cam)
        return cameras

    def list_features(self) -> list[str]:
        """Fetch valid feature keys from GET /api/features (REKHA_FEATURES)."""
        if not self.server_api_url:
            raise ServerNotConfiguredError("Set SERVER_API_URL in .env to fetch features.")
        routes = self.discovery.resolve(force=False)
        if not routes.features_path:
            raise ServerNotConfiguredError(
                self._not_configured_message("features catalog", "SERVER_FEATURES_PATH", routes)
            )

        def _do(r: DiscoveredRoutes) -> httpx2.Response:
            assert r.features_path and self.server_api_url
            url = _build_same_origin_url(
                self.server_api_url,
                r.features_path,
                tenant_id=self.tenant_id,
            )
            with self._client() as client:
                return client.get(url, headers=_auth_headers(self.api_token))

        resp = self._request_with_rediscovery(route_field="features_path", build_request=_do)
        resp.raise_for_status()
        return _normalize_feature_list(resp.json())

    def fetch_snapshot(
        self,
        cam_id: str,
        *,
        device_id: Optional[str] = None,
        stream_path: str = "",
    ) -> SnapshotResult:
        if not self.server_api_url:
            raise ServerNotConfiguredError("Set SERVER_API_URL in .env to enable live snapshots.")
        routes = self.discovery.resolve(force=False)
        if not routes.snapshot_path_template:
            raise ServerNotConfiguredError(
                self._not_configured_message("snapshot", "SERVER_SNAPSHOT_PATH_TEMPLATE", routes)
            )

        params = {"device_id": device_id} if device_id else {}

        def _do(r: DiscoveredRoutes) -> httpx2.Response:
            assert r.snapshot_path_template and self.server_api_url
            url = _build_same_origin_url(
                self.server_api_url,
                r.snapshot_path_template,
                tenant_id=self.tenant_id,
                cam_id=cam_id,
                stream_path=stream_path,
            )
            with self._client(timeout_sec=self.snapshot_timeout_sec) as client:
                return client.get(url, params=params, headers=_auth_headers(self.api_token))

        resp = self._request_with_rediscovery(route_field="snapshot_path_template", build_request=_do)
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "image/jpeg").split(";", 1)[0].strip()
        if not content_type.startswith("image/"):
            raise ValueError(f"Expected image snapshot from server, got {content_type!r}")
        snapshot_source = resp.headers.get("x-snapshot-source")
        return SnapshotResult(content=resp.content, content_type=content_type, source=snapshot_source)

    def update_camera_config(
        self,
        cam_id: str,
        update: CameraConfigUpdate,
        *,
        device_id: Optional[str] = None,
        stream_path: str = "",
    ) -> dict[str, Any]:
        if not self.server_api_url:
            raise ServerNotConfiguredError("Set SERVER_API_URL in .env to push camera updates.")
        body = update.to_patch_body()
        routes = self.discovery.resolve(force=False)
        if not routes.camera_update_path_template:
            raise ServerNotConfiguredError(
                self._not_configured_message("camera update", "SERVER_CAMERA_UPDATE_PATH_TEMPLATE", routes)
            )

        params = {"device_id": device_id} if device_id else {}

        def _do(r: DiscoveredRoutes) -> httpx2.Response:
            assert r.camera_update_path_template and self.server_api_url
            method = (r.camera_update_method or "PATCH").upper()
            url = _build_same_origin_url(
                self.server_api_url,
                r.camera_update_path_template,
                tenant_id=self.tenant_id,
                cam_id=cam_id,
                stream_path=stream_path,
            )
            with self._client() as client:
                return client.request(
                    method,
                    url,
                    params=params,
                    json=body,
                    headers=_auth_headers(self.api_token),
                )

        resp = self._request_with_rediscovery(
            route_field="camera_update_path_template",
            build_request=_do,
        )
        resp.raise_for_status()
        return resp.json() if resp.content else {"ok": True}
