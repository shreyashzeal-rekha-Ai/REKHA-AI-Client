"""Configuration for RekhaAIClient (alert consumer + web UI)."""

from __future__ import annotations

from pathlib import Path
from typing import Literal, Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class TenantClientSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    expected_tenant_id: str = "tenant_a"
    bucket_name: str = ""
    bucket_prefix: str = ""
    bucket_region: str = "us-east-1"
    s3_endpoint_url: Optional[str] = None
    aws_access_key_id: Optional[str] = None
    aws_secret_access_key: Optional[str] = None
    aws_session_token: Optional[str] = None

    poll_interval_sec: int = Field(default=10, ge=1, le=3600)
    state_file: Path = Field(default=Path("./data/tenant_cursor.json"))
    download_dir: Path = Field(default=Path("./data/alerts"))
    download_media: bool = True

    sink_mode: Literal["stdout", "jsonl", "webhook"] = "jsonl"
    sink_jsonl_path: Path = Field(default=Path("./data/alerts.jsonl"))
    webhook_url: Optional[str] = None
    webhook_secret: Optional[str] = None

    # Optional server shortcut (ONLY for server_access="read_write" tenants).
    # SERVER_API_TOKEN MUST be a tenant token (rkt_...), NOT X-Admin-Key or edge rkd_...
    use_server_api_shortcut: bool = False
    server_api_url: Optional[str] = None
    server_api_token: Optional[str] = None
    snapshot_timeout_sec: float = Field(default=15.0, ge=10.0, le=60.0)

    # Standardized camera preview & config routes on RekhaAIServer (never direct to edge)
    server_auto_discover: bool = True
    server_discovery_ttl_sec: int = Field(default=300, ge=5, le=86400)
    server_cameras_path: Optional[str] = None
    server_camera_update_path_template: Optional[str] = None
    server_camera_update_method: Optional[Literal["PATCH", "PUT", "POST"]] = None
    server_snapshot_path_template: Optional[str] = None
    server_features_path: Optional[str] = None
    server_stream_url_template: Optional[str] = None

    # Local web UI server
    web_host: str = "127.0.0.1"
    web_port: int = Field(default=8080, ge=1, le=65535)
    web_background_poll: bool = False

    log_level: str = "INFO"

    @field_validator(
        "s3_endpoint_url",
        "aws_access_key_id",
        "aws_secret_access_key",
        "aws_session_token",
        "server_api_url",
        "server_api_token",
        "server_cameras_path",
        "server_camera_update_path_template",
        "server_camera_update_method",
        "server_snapshot_path_template",
        "server_features_path",
        "server_stream_url_template",
        "webhook_url",
        "webhook_secret",
        mode="before",
    )
    @classmethod
    def _empty_to_none(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value

    @property
    def camera_api_configured(self) -> bool:
        return bool(self.server_api_url and self.server_cameras_path)

    @property
    def camera_update_configured(self) -> bool:
        return bool(self.server_api_url and self.server_camera_update_path_template)

    @property
    def snapshot_proxy_configured(self) -> bool:
        return bool(self.server_api_url and self.server_snapshot_path_template)
