"""Automatic route discovery for RekhaAIServer (manifest + FastAPI OpenAPI).

Discovery ONLY contacts the user-configured SERVER_API_URL origin and never
guesses or probes undocumented hosts. Explicit .env overrides always win.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Optional
from urllib.parse import urlparse

import httpx2
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

_CAM_PARAM_RE = re.compile(r"\{(?:cam_id|camera_id|id)\}")
_ANY_PARAM_RE = re.compile(r"\{([^}]+)\}")
_MANIFEST_PATHS = ("/.well-known/rekha-client.json", "/api/client/config")
_OPENAPI_PATH = "/openapi.json"
_EXCLUDED_SEGMENTS = ("/edge/", "/pair", "/heartbeat", "/revoke", "/mediamtx-auth")


class DiscoveredRoutes(BaseModel):
    source: str = "none"  # none | env | manifest | openapi | mixed
    cameras_path: Optional[str] = None
    camera_update_path_template: Optional[str] = None
    camera_update_method: Optional[str] = None
    snapshot_path_template: Optional[str] = None
    stream_url_template: Optional[str] = None
    alerts_path: Optional[str] = None
    features_path: Optional[str] = None
    checked: list[str] = Field(default_factory=list)
    discovered_at: Optional[float] = None
    error: Optional[str] = None


def _is_valid_relative_path(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("/") and "://" not in value and "\n" not in value


def _is_valid_stream_template(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    parsed = urlparse(value.strip())
    return parsed.scheme in {"http", "https", "rtsp", "rtsps"} and bool(parsed.netloc)


def _allowed_params(path: str, *, allow_cam_id: bool) -> bool:
    params = _ANY_PARAM_RE.findall(path)
    allowed = {"tenant_id"}
    if allow_cam_id:
        allowed |= {"cam_id", "camera_id", "id"}
    return all(p in allowed for p in params)


def _is_excluded(path: str) -> bool:
    low = path.lower()
    return any(marker in low for marker in _EXCLUDED_SEGMENTS)


def _is_admin_path(path: str) -> bool:
    return "/admin/" in path.lower()


def _parse_manifest(data: dict[str, Any]) -> DiscoveredRoutes:
    routes = DiscoveredRoutes(source="manifest")
    for field in (
        "cameras_path",
        "camera_update_path_template",
        "snapshot_path_template",
        "alerts_path",
        "features_path",
    ):
        val = data.get(field)
        if _is_valid_relative_path(val):
            setattr(routes, field, val)
    method = data.get("camera_update_method")
    if isinstance(method, str) and method.upper() in {"PATCH", "PUT", "POST"}:
        routes.camera_update_method = method.upper()
    stream_tpl = data.get("stream_url_template")
    if _is_valid_stream_template(stream_tpl):
        routes.stream_url_template = stream_tpl.strip()
    return routes


def parse_openapi_routes(spec: dict[str, Any]) -> DiscoveredRoutes:
    """Infer tenant camera, snapshot, update, and alerts routes from an OpenAPI spec."""
    paths_obj = spec.get("paths")
    if not isinstance(paths_obj, dict):
        return DiscoveredRoutes(source="none", error="OpenAPI spec missing 'paths' object")

    list_candidates: list[tuple[tuple[int, int, int, str], str]] = []
    update_candidates: list[tuple[tuple[int, int, int, int, str], str, str]] = []
    snap_candidates: list[tuple[tuple[int, int, int, str], str]] = []
    alert_candidates: list[tuple[tuple[int, int, str], str]] = []
    feature_candidates: list[tuple[tuple[int, int, str], str]] = []

    for path, ops in paths_obj.items():
        if not isinstance(path, str) or not _is_valid_relative_path(path) or not isinstance(ops, dict):
            continue
        if _is_excluded(path):
            continue

        low = path.lower()
        methods = {k.lower() for k in ops.keys() if isinstance(k, str)}
        is_admin = 1 if _is_admin_path(path) else 0
        has_camera_word = "camera" in low or "/cams" in low
        has_cam_param = bool(_CAM_PARAM_RE.search(path))

        # 1. List cameras (GET)
        if (
            "get" in methods
            and has_camera_word
            and not has_cam_param
            and _allowed_params(path, allow_cam_id=False)
            and not any(s in low for s in ("snapshot", "frame", "preview", "stream", "zone", "alert", "health"))
        ):
            prefers_api = 0 if low.startswith("/api/") else 1
            list_candidates.append(((is_admin, prefers_api, len(path), path), path))

        # 2. Camera snapshot/frame preview (GET)
        if (
            "get" in methods
            and has_camera_word
            and has_cam_param
            and _allowed_params(path, allow_cam_id=True)
            and any(s in low for s in ("snapshot", "frame", "preview", "still"))
        ):
            snap_rank = 0 if "snapshot" in low else (1 if "frame" in low else 2)
            snap_candidates.append(((is_admin, snap_rank, len(path), path), path))

        # 3. Update camera config/zones/features (PATCH > PUT > POST /config)
        if (
            has_camera_word
            and has_cam_param
            and _allowed_params(path, allow_cam_id=True)
            and not any(s in low for s in ("snapshot", "frame", "preview", "stream", "delete", "status"))
        ):
            for method_name, method_rank in (("patch", 0), ("put", 1), ("post", 2)):
                if method_name not in methods:
                    continue
                if method_name == "post" and "config" not in low and "zone" not in low:
                    continue
                config_bonus = 0 if low.rstrip("/").endswith("/config") else (1 if "config" not in low and "zone" not in low else 2)
                update_candidates.append(
                    ((is_admin, config_bonus, method_rank, len(path), path), path, method_name.upper())
                )

        # 4. Alerts endpoint (GET)
        if (
            "get" in methods
            and not has_cam_param
            and _allowed_params(path, allow_cam_id=False)
            and low.rstrip("/").endswith("/alerts")
        ):
            exact_bonus = 0 if low.rstrip("/") == "/api/alerts" else 1
            alert_candidates.append(((is_admin, exact_bonus, path), path))

        # 5. Features catalog endpoint (GET /api/features)
        if (
            "get" in methods
            and not has_cam_param
            and _allowed_params(path, allow_cam_id=False)
            and low.rstrip("/").endswith("/features")
        ):
            exact_bonus = 0 if low.rstrip("/") == "/api/features" else 1
            feature_candidates.append(((is_admin, exact_bonus, path), path))

    routes = DiscoveredRoutes(source="openapi")
    if list_candidates:
        list_candidates.sort(key=lambda item: item[0])
        routes.cameras_path = list_candidates[0][1]
    if snap_candidates:
        snap_candidates.sort(key=lambda item: item[0])
        routes.snapshot_path_template = snap_candidates[0][1]
    if update_candidates:
        update_candidates.sort(key=lambda item: item[0])
        routes.camera_update_path_template = update_candidates[0][1]
        routes.camera_update_method = update_candidates[0][2]
    if alert_candidates:
        alert_candidates.sort(key=lambda item: item[0])
        routes.alerts_path = alert_candidates[0][1]
    if feature_candidates:
        feature_candidates.sort(key=lambda item: item[0])
        routes.features_path = feature_candidates[0][1]
    return routes


class ServerRouteDiscovery:
    """Discovers and caches RekhaAIServer routes with explicit-override precedence."""

    def __init__(
        self,
        *,
        server_api_url: Optional[str],
        api_token: Optional[str] = None,
        enabled: bool = True,
        ttl_sec: int = 300,
        timeout_sec: float = 5.0,
        env_overrides: Optional[dict[str, Optional[str]]] = None,
        transport: Optional[httpx2.BaseTransport] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.server_api_url = server_api_url.rstrip("/") if server_api_url else None
        self.api_token = api_token
        self.enabled = enabled
        self.ttl_sec = max(5, ttl_sec)
        self.timeout_sec = timeout_sec
        self.env_overrides = dict(env_overrides or {})
        self._transport = transport
        self._clock = clock
        self._lock = threading.RLock()
        self._cached: Optional[DiscoveredRoutes] = None

    def _merge_with_env(self, remote: DiscoveredRoutes) -> DiscoveredRoutes:
        merged = remote.model_copy(deep=True)
        has_env = False
        has_remote = any(
            getattr(remote, f)
            for f in (
                "cameras_path",
                "camera_update_path_template",
                "snapshot_path_template",
                "stream_url_template",
                "alerts_path",
                "features_path",
            )
        )
        for field in (
            "cameras_path",
            "camera_update_path_template",
            "camera_update_method",
            "snapshot_path_template",
            "stream_url_template",
            "alerts_path",
            "features_path",
        ):
            override = self.env_overrides.get(field)
            if override:
                setattr(merged, field, override)
                if field != "camera_update_method":
                    has_env = True

        if has_env and has_remote:
            merged.source = f"env+{remote.source}"
        elif has_env:
            merged.source = "env"
        elif has_remote:
            merged.source = remote.source
        else:
            merged.source = "none"
        merged.discovered_at = self._clock()
        return merged

    def _needs_remote_discovery(self) -> bool:
        if not self.enabled or not self.server_api_url:
            return False
        required = (
            "cameras_path",
            "camera_update_path_template",
            "snapshot_path_template",
            "stream_url_template",
            "features_path",
        )
        return any(not self.env_overrides.get(f) for f in required)

    def current(self) -> DiscoveredRoutes:
        with self._lock:
            if self._cached is not None:
                return self._cached.model_copy(deep=True)
            return self._merge_with_env(DiscoveredRoutes(source="none"))

    def resolve(self, *, force: bool = False) -> DiscoveredRoutes:
        """Return cached routes, refreshing from manifest or /openapi.json if stale/forced."""
        with self._lock:
            now = self._clock()
            if (
                not force
                and self._cached is not None
                and self._cached.discovered_at is not None
                and (now - self._cached.discovered_at) < self.ttl_sec
            ):
                return self._cached.model_copy(deep=True)

            if not self._needs_remote_discovery():
                self._cached = self._merge_with_env(DiscoveredRoutes(source="none"))
                return self._cached.model_copy(deep=True)

            assert self.server_api_url is not None
            headers = {"User-Agent": "rekha-client/1.0"}
            if self.api_token:
                headers["Authorization"] = f"Bearer {self.api_token}"
            checked: list[str] = []
            remote = DiscoveredRoutes(source="none")
            last_error: Optional[str] = None

            with httpx2.Client(
                timeout=self.timeout_sec,
                transport=self._transport,
                follow_redirects=False,
                verify=True,
            ) as client:
                # 1. Preferred: explicit client discovery manifest (can also carry stream_url_template)
                for path in _MANIFEST_PATHS:
                    checked.append(path)
                    try:
                        resp = client.get(f"{self.server_api_url}{path}", headers=headers)
                    except httpx2.HTTPError as exc:
                        last_error = str(exc)
                        continue
                    if resp.status_code == 200:
                        try:
                            data = resp.json()
                            if isinstance(data, dict):
                                parsed = _parse_manifest(data)
                                if any(
                                    (
                                        parsed.cameras_path,
                                        parsed.camera_update_path_template,
                                        parsed.snapshot_path_template,
                                        parsed.stream_url_template,
                                        parsed.alerts_path,
                                        parsed.features_path,
                                    )
                                ):
                                    remote = parsed
                                    break
                        except ValueError as exc:
                            last_error = f"Invalid JSON from {path}: {exc}"

                # 2. Fallback / supplement: standard FastAPI /openapi.json schema inspection
                needs_openapi = remote.source == "none" or not all(
                    (
                        remote.cameras_path,
                        remote.camera_update_path_template,
                        remote.snapshot_path_template,
                        remote.features_path,
                        remote.alerts_path,
                    )
                )
                if needs_openapi:
                    checked.append(_OPENAPI_PATH)
                    try:
                        resp = client.get(f"{self.server_api_url}{_OPENAPI_PATH}", headers=headers)
                        if resp.status_code == 200:
                            spec = resp.json()
                            if isinstance(spec, dict):
                                openapi_routes = parse_openapi_routes(spec)
                                if remote.source == "none":
                                    remote = openapi_routes
                                    last_error = remote.error
                                else:
                                    supplemented = False
                                    for field in (
                                        "cameras_path",
                                        "camera_update_path_template",
                                        "camera_update_method",
                                        "snapshot_path_template",
                                        "alerts_path",
                                        "features_path",
                                    ):
                                        if not getattr(remote, field) and getattr(openapi_routes, field):
                                            setattr(remote, field, getattr(openapi_routes, field))
                                            supplemented = True
                                    if supplemented:
                                        remote.source = "manifest+openapi"
                        elif resp.status_code != 404 and remote.source == "none":
                            last_error = f"{_OPENAPI_PATH} returned HTTP {resp.status_code}"
                    except (httpx2.HTTPError, ValueError) as exc:
                        if remote.source == "none":
                            last_error = str(exc)

            remote.checked = checked
            if last_error and remote.source == "none":
                remote.error = last_error
            self._cached = self._merge_with_env(remote)
            logger.info(
                "Server route discovery finished (source=%s, cameras=%s, update=%s %s, snapshot=%s)",
                self._cached.source,
                self._cached.cameras_path,
                self._cached.camera_update_method,
                self._cached.camera_update_path_template,
                self._cached.snapshot_path_template,
            )
            return self._cached.model_copy(deep=True)
