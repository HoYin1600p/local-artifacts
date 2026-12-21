"""Cross-platform server and client configuration loaders (TOML + env)."""

from __future__ import annotations

import ipaddress
import os
import sys
import tomllib
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from local_artifacts.core.constants import (
    DEFAULT_BRIDGE_HEALTH_PORT,
    DEFAULT_CSRF_TTL_SEC,
    DEFAULT_LEASE_MAX_DURATION_MS,
    DEFAULT_LEASE_TTL_MS,
    DEFAULT_MAX_ARTIFACT_MEDIA_BYTES,
    DEFAULT_MAX_ARTIFACT_MEDIA_COUNT,
    DEFAULT_MAX_DELIVERY_ATTEMPTS,
    DEFAULT_MAX_IN_FLIGHT,
    DEFAULT_MAX_MEDIA_BYTES,
    DEFAULT_MAX_TOTAL_MEDIA_BYTES,
    DEFAULT_MEDIA_TOKEN_TTL_SEC,
    DEFAULT_RETENTION_CHANGELOG_DAYS,
    DEFAULT_RETENTION_DELIVERIES_DAYS,
    DEFAULT_RETENTION_LIVE_EVENTS_DAYS,
    DEFAULT_SERVER_BIND_HOST,
    DEFAULT_SERVER_BIND_PORT,
    DEFAULT_SSE_HEARTBEAT_INTERVAL_SEC,
    DEFAULT_WAKE_RATE_LIMIT_PER_MIN,
    AuthMode,
)
from local_artifacts.core.security import parse_bridge_token_map


def default_client_config_dir() -> Path:
    """Return OS-appropriate client config directory with zero hardcoded users."""
    env_override = os.environ.get("LOCAL_ARTIFACTS_CONFIG_DIR")
    if env_override:
        return Path(env_override)
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "local-artifacts"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "local-artifacts"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    return (Path(xdg) if xdg else Path.home() / ".config") / "local-artifacts"


def default_client_state_dir() -> Path:
    """Return OS-appropriate client state directory for bridge_state.db and logs."""
    env_override = os.environ.get("LOCAL_ARTIFACTS_STATE_DIR")
    if env_override:
        return Path(env_override)
    if sys.platform == "win32":
        return default_client_config_dir()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "local-artifacts" / "state"
    xdg = os.environ.get("XDG_STATE_HOME")
    return (Path(xdg) if xdg else Path.home() / ".local" / "state") / "local-artifacts"


def default_client_config_path() -> Path:
    env_override = os.environ.get("LOCAL_ARTIFACTS_CONFIG")
    if env_override:
        return Path(env_override)
    return default_client_config_dir() / "config.toml"


def is_loopback_host(host: str) -> bool:
    normalized = host.strip().lower().strip("[]")
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def origin_of(url: str) -> str:
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid URL (missing scheme or host): {url}")
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


def _env_bool(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    if val is None or val == "":
        return default
    return int(val.strip())


def _env_csv(name: str) -> list[str]:
    raw = os.environ.get(name, "")
    return [item.strip() for item in raw.split(",") if item.strip()]


class ServerConfig(BaseModel):
    bind_host: str = DEFAULT_SERVER_BIND_HOST
    bind_port: int = DEFAULT_SERVER_BIND_PORT
    allow_proxy_bind: bool = False
    public_base_url: str = f"http://127.0.0.1:{DEFAULT_SERVER_BIND_PORT}"
    db_path: Path = Path("artifacts.db")
    sqlite_synchronous: str = "FULL"
    auth_mode: AuthMode = AuthMode.TAILSCALE_HEADER
    allowed_tailscale_users: list[str] = Field(default_factory=list)
    agent_token: str = ""
    admin_token: str = ""
    browser_token: str = ""
    csrf_secret: str = ""
    bridge_tokens: dict[str, str] = Field(default_factory=dict)
    client_agent_tokens: dict[str, str] = Field(default_factory=dict)
    forwarded_allow_ips: str = ""
    lease_ttl_ms: int = DEFAULT_LEASE_TTL_MS
    lease_max_duration_ms: int = DEFAULT_LEASE_MAX_DURATION_MS
    max_delivery_attempts: int = DEFAULT_MAX_DELIVERY_ATTEMPTS
    csrf_ttl_sec: int = DEFAULT_CSRF_TTL_SEC
    wake_rate_limit_per_min: int = DEFAULT_WAKE_RATE_LIMIT_PER_MIN
    retention_deliveries_days: int = DEFAULT_RETENTION_DELIVERIES_DAYS
    retention_changelog_days: int = DEFAULT_RETENTION_CHANGELOG_DAYS
    retention_live_events_days: int = DEFAULT_RETENTION_LIVE_EVENTS_DAYS
    scheduler_tick_sec: float = 1.0
    sse_heartbeat_interval_sec: float = DEFAULT_SSE_HEARTBEAT_INTERVAL_SEC
    max_media_bytes: int = DEFAULT_MAX_MEDIA_BYTES
    max_artifact_media_bytes: int = DEFAULT_MAX_ARTIFACT_MEDIA_BYTES
    max_total_media_bytes: int = DEFAULT_MAX_TOTAL_MEDIA_BYTES
    max_artifact_media_count: int = DEFAULT_MAX_ARTIFACT_MEDIA_COUNT
    media_token_ttl_sec: int = DEFAULT_MEDIA_TOKEN_TTL_SEC

    @property
    def public_origin(self) -> str:
        return origin_of(self.public_base_url)

    @property
    def media_dir(self) -> Path:
        return self.db_path.parent / "media"

    def validate_startup(self) -> None:
        """Fail fast on unsafe bind/auth combinations before serving traffic."""
        if not is_loopback_host(self.bind_host) and not self.allow_proxy_bind:
            raise ValueError(
                f"Refusing non-loopback bind_host={self.bind_host!r} without "
                "LOCAL_ARTIFACTS_ALLOW_PROXY_BIND=true (--allow-proxy-bind)."
            )
        if self.sqlite_synchronous.upper() not in {"FULL", "NORMAL"}:
            raise ValueError("sqlite_synchronous must be FULL or NORMAL")
        if self.auth_mode == AuthMode.NONE:
            host = (urlparse(self.public_base_url).hostname or "").lower()
            if not is_loopback_host(host) or not is_loopback_host(self.bind_host):
                raise ValueError(
                    f"AUTH_MODE=none is allowed only for localhost/loopback bind_host and PUBLIC_BASE_URL, "
                    f"got bind_host={self.bind_host!r}, public_host={host!r}"
                )
        if self.auth_mode == AuthMode.TAILSCALE_HEADER and not self.allowed_tailscale_users:
            raise ValueError(
                "AUTH_MODE=tailscale_header requires LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS "
                "(comma-separated logins, or explicit '*' to allow every user on the tailnet)."
            )
        if self.auth_mode == AuthMode.BEARER_ONLY and not self.browser_token:
            raise ValueError("AUTH_MODE=bearer_only requires LOCAL_ARTIFACTS_BROWSER_TOKEN")
        if self.auth_mode in {AuthMode.TAILSCALE_HEADER, AuthMode.BEARER_ONLY} and not self.csrf_secret:
            raise ValueError("LOCAL_ARTIFACTS_CSRF_SECRET is required")
        if self.max_media_bytes < 1:
            raise ValueError("max_media_bytes must be >= 1")
        if self.max_artifact_media_bytes < self.max_media_bytes:
            raise ValueError("max_artifact_media_bytes must be >= max_media_bytes")
        if self.max_total_media_bytes < self.max_artifact_media_bytes:
            raise ValueError("max_total_media_bytes must be >= max_artifact_media_bytes")
        if self.max_artifact_media_count < 1:
            raise ValueError("max_artifact_media_count must be >= 1")
        if self.media_token_ttl_sec < 60:
            raise ValueError("media_token_ttl_sec must be >= 60")

    @classmethod
    def from_env(cls, overrides: dict[str, Any] | None = None) -> ServerConfig:
        auth_raw = os.environ.get("LOCAL_ARTIFACTS_AUTH_MODE", AuthMode.TAILSCALE_HEADER.value).strip().lower()
        tick_raw = os.environ.get("LOCAL_ARTIFACTS_SCHEDULER_TICK_SEC", "").strip()
        hb_raw = os.environ.get("LOCAL_ARTIFACTS_SSE_HEARTBEAT_INTERVAL_SEC", "").strip()
        data: dict[str, Any] = {
            "bind_host": os.environ.get("LOCAL_ARTIFACTS_BIND_HOST", DEFAULT_SERVER_BIND_HOST).strip(),
            "bind_port": _env_int("LOCAL_ARTIFACTS_BIND_PORT", DEFAULT_SERVER_BIND_PORT),
            "allow_proxy_bind": _env_bool("LOCAL_ARTIFACTS_ALLOW_PROXY_BIND", False),
            "public_base_url": os.environ.get(
                "LOCAL_ARTIFACTS_PUBLIC_BASE_URL",
                f"http://127.0.0.1:{_env_int('LOCAL_ARTIFACTS_BIND_PORT', DEFAULT_SERVER_BIND_PORT)}",
            ).rstrip("/"),
            "db_path": Path(os.environ.get("LOCAL_ARTIFACTS_DB_PATH", "artifacts.db")),
            "sqlite_synchronous": os.environ.get("LOCAL_ARTIFACTS_SQLITE_SYNCHRONOUS", "FULL").strip().upper(),
            "auth_mode": AuthMode(auth_raw),
            "allowed_tailscale_users": [u.lower() for u in _env_csv("LOCAL_ARTIFACTS_ALLOWED_TAILSCALE_USERS")],
            "agent_token": os.environ.get("LOCAL_ARTIFACTS_AGENT_TOKEN", ""),
            "admin_token": os.environ.get("LOCAL_ARTIFACTS_ADMIN_TOKEN", ""),
            "browser_token": os.environ.get("LOCAL_ARTIFACTS_BROWSER_TOKEN", ""),
            "csrf_secret": os.environ.get("LOCAL_ARTIFACTS_CSRF_SECRET", ""),
            "bridge_tokens": parse_bridge_token_map(os.environ.get("LOCAL_ARTIFACTS_BRIDGE_TOKENS", "")),
            "client_agent_tokens": parse_bridge_token_map(
                os.environ.get("LOCAL_ARTIFACTS_CLIENT_AGENT_TOKENS", "")
            ),
            "forwarded_allow_ips": os.environ.get("LOCAL_ARTIFACTS_FORWARDED_ALLOW_IPS", "").strip(),
            "lease_ttl_ms": _env_int("LOCAL_ARTIFACTS_LEASE_TTL_MS", DEFAULT_LEASE_TTL_MS),
            "lease_max_duration_ms": _env_int(
                "LOCAL_ARTIFACTS_LEASE_MAX_DURATION_MS", DEFAULT_LEASE_MAX_DURATION_MS
            ),
            "max_delivery_attempts": _env_int(
                "LOCAL_ARTIFACTS_MAX_DELIVERY_ATTEMPTS", DEFAULT_MAX_DELIVERY_ATTEMPTS
            ),
            "csrf_ttl_sec": _env_int("LOCAL_ARTIFACTS_CSRF_TTL_SEC", DEFAULT_CSRF_TTL_SEC),
            "wake_rate_limit_per_min": _env_int(
                "LOCAL_ARTIFACTS_WAKE_RATE_LIMIT_PER_MIN", DEFAULT_WAKE_RATE_LIMIT_PER_MIN
            ),
            "retention_deliveries_days": _env_int(
                "LOCAL_ARTIFACTS_RETENTION_DELIVERIES_DAYS", DEFAULT_RETENTION_DELIVERIES_DAYS
            ),
            "retention_changelog_days": _env_int(
                "LOCAL_ARTIFACTS_RETENTION_CHANGELOG_DAYS", DEFAULT_RETENTION_CHANGELOG_DAYS
            ),
            "retention_live_events_days": _env_int(
                "LOCAL_ARTIFACTS_RETENTION_LIVE_EVENTS_DAYS", DEFAULT_RETENTION_LIVE_EVENTS_DAYS
            ),
            "scheduler_tick_sec": float(tick_raw) if tick_raw else 1.0,
            "sse_heartbeat_interval_sec": float(hb_raw) if hb_raw else DEFAULT_SSE_HEARTBEAT_INTERVAL_SEC,
            "max_media_bytes": _env_int("LOCAL_ARTIFACTS_MAX_MEDIA_BYTES", DEFAULT_MAX_MEDIA_BYTES),
            "max_artifact_media_bytes": _env_int(
                "LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_BYTES", DEFAULT_MAX_ARTIFACT_MEDIA_BYTES
            ),
            "max_total_media_bytes": _env_int(
                "LOCAL_ARTIFACTS_MAX_TOTAL_MEDIA_BYTES", DEFAULT_MAX_TOTAL_MEDIA_BYTES
            ),
            "max_artifact_media_count": _env_int(
                "LOCAL_ARTIFACTS_MAX_ARTIFACT_MEDIA_COUNT", DEFAULT_MAX_ARTIFACT_MEDIA_COUNT
            ),
            "media_token_ttl_sec": _env_int(
                "LOCAL_ARTIFACTS_MEDIA_TOKEN_TTL_SEC", DEFAULT_MEDIA_TOKEN_TTL_SEC
            ),
        }
        if overrides:
            data.update(overrides)
        return cls(**data)


class BridgePolicy(BaseModel):
    """Local security policy enforced by the bridge daemon on incoming fallback targets."""

    allowed_cwds: list[str] = Field(default_factory=list)
    allowed_profiles: list[str] = Field(default_factory=lambda: ["default"])
    allowed_projects: list[str] = Field(default_factory=list)
    allow_project_fallback: bool = False
    allow_new_session_fallback: bool = False
    allow_unattended_exec: bool = False
    auto_retry_uncertain: bool = False


class HarnessBinaryOverrides(BaseModel):
    antigravity: str = ""
    hermes: str = ""
    codex: str = ""


class ClientConfig(BaseModel):
    server_url: str = f"http://127.0.0.1:{DEFAULT_SERVER_BIND_PORT}"
    agent_token: str = ""
    bridge_token: str = ""
    client_id: str = ""
    bridge_health_port: int = DEFAULT_BRIDGE_HEALTH_PORT
    max_in_flight: int = DEFAULT_MAX_IN_FLIGHT
    wake_timeout_sec: int = 540
    state_dir: Path = Field(default_factory=default_client_state_dir)
    policy: BridgePolicy = Field(default_factory=BridgePolicy)
    binaries: HarnessBinaryOverrides = Field(default_factory=HarnessBinaryOverrides)

    @property
    def bridge_db_path(self) -> Path:
        return self.state_dir / "bridge_state.db"

    @property
    def ws_url(self) -> str:
        parsed = urlparse(self.server_url.rstrip("/"))
        ws_scheme = "wss" if parsed.scheme == "https" else "ws"
        return f"{ws_scheme}://{parsed.netloc}{parsed.path}/api/v1/bridge/ws"

    @classmethod
    def load(cls, path: Path | None = None) -> ClientConfig:
        cfg_path = path or default_client_config_path()
        raw: dict[str, Any] = {}
        if cfg_path.is_file():
            with cfg_path.open("rb") as fh:
                raw = tomllib.load(fh)
        data: dict[str, Any] = {
            "server_url": raw.get("server_url", cls.model_fields["server_url"].default),
            "agent_token": raw.get("agent_token", ""),
            "bridge_token": raw.get("bridge_token", ""),
            "client_id": raw.get("client_id", ""),
            "bridge_health_port": raw.get("bridge_health_port", DEFAULT_BRIDGE_HEALTH_PORT),
            "max_in_flight": raw.get("max_in_flight", DEFAULT_MAX_IN_FLIGHT),
            "wake_timeout_sec": raw.get("wake_timeout_sec", 540),
            "state_dir": Path(raw["state_dir"]) if raw.get("state_dir") else default_client_state_dir(),
            "policy": BridgePolicy(**raw.get("policy", {})),
            "binaries": HarnessBinaryOverrides(**raw.get("binaries", {})),
        }
        # Environment variables always take precedence over config.toml
        if os.environ.get("LOCAL_ARTIFACTS_URL"):
            data["server_url"] = os.environ["LOCAL_ARTIFACTS_URL"].rstrip("/")
        if os.environ.get("LOCAL_ARTIFACTS_AGENT_TOKEN"):
            data["agent_token"] = os.environ["LOCAL_ARTIFACTS_AGENT_TOKEN"]
        elif os.environ.get("LOCAL_ARTIFACTS_TOKEN"):
            data["agent_token"] = os.environ["LOCAL_ARTIFACTS_TOKEN"]
        if os.environ.get("LOCAL_ARTIFACTS_BRIDGE_TOKEN"):
            data["bridge_token"] = os.environ["LOCAL_ARTIFACTS_BRIDGE_TOKEN"]
        if os.environ.get("LOCAL_ARTIFACTS_CLIENT_ID"):
            data["client_id"] = os.environ["LOCAL_ARTIFACTS_CLIENT_ID"]
        if os.environ.get("LOCAL_ARTIFACTS_STATE_DIR"):
            data["state_dir"] = Path(os.environ["LOCAL_ARTIFACTS_STATE_DIR"])
        return cls(**data)
