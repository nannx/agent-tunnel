"""Gateway configuration: GATEWAY_* with legacy WAKE_* fallbacks."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _split_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


def _first_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    return ""


def _to_bool(val: str | None, default: bool = False) -> bool:
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _to_int(val: str | None, default: int) -> int:
    try:
        return int(val) if val not in (None, "") else default
    except ValueError:
        return default


def _to_float(val: str | None, default: float) -> float:
    try:
        return float(val) if val not in (None, "") else default
    except ValueError:
        return default


@dataclass
class GatewayConfig:
    bind_host: str = "127.0.0.1"
    bind_port: int = 8787
    upstream_url: str = ""
    public_url: str = ""
    desktop_macs: list[str] = field(default_factory=list)
    broadcast_addrs: list[str] = field(default_factory=lambda: ["255.255.255.255"])
    desktop_ip: str | None = None
    wol_port: int = 9
    allowed_origins: list[str] = field(default_factory=list)
    allowed_logins: list[str] = field(default_factory=list)
    require_tailscale_header: bool = True
    gateway_token: str | None = None
    wake_on_app_open: bool = False
    wake_timeout_sec: float = 90.0
    wol_cooldown_sec: float = 2.0
    wol_burst_repeats: int = 3
    wol_burst_interval_sec: float = 1.2
    wol_retry_interval_sec: float = 10.0
    health_probe_interval_sec: float = 1.5
    state_dir: Path = field(
        default_factory=lambda: Path.home() / ".local" / "state" / "agent-tunnel-gateway"
    )
    client_dist_dir: Path | None = None
    ntfy_base_url: str | None = None
    storage_public_url: str = ""
    storage_lan_url: str = ""
    storage_secret: str = ""
    storage_presign_ttl_sec: int = 3600
    storage_max_upload_mb: int = 500

    def __post_init__(self) -> None:
        self.upstream_url = (self.upstream_url or "").strip().rstrip("/")
        self.public_url = (self.public_url or "").strip().rstrip("/")
        self.storage_public_url = (self.storage_public_url or "").strip().rstrip("/")
        self.storage_lan_url = (self.storage_lan_url or "").strip().rstrip("/")
        self.storage_secret = (self.storage_secret or "").strip()
        self.state_dir = Path(self.state_dir).expanduser()
        if self.client_dist_dir is not None:
            self.client_dist_dir = Path(self.client_dist_dir).expanduser()
        if self.gateway_token is not None:
            self.gateway_token = self.gateway_token.strip() or None
        if self.desktop_ip:
            self.desktop_ip = self.desktop_ip.strip() or None

    @property
    def db_path(self) -> Path:
        return self.state_dir / "gateway.db"

    @property
    def viz_cache_dir(self) -> Path:
        return self.state_dir / "viz_cache"

    @property
    def upstream_ws_url(self) -> str:
        base = self.upstream_url
        if base.startswith("https://"):
            return "wss://" + base[len("https://") :]
        if base.startswith("http://"):
            return "ws://" + base[len("http://") :]
        return base

    @classmethod
    def from_env(cls) -> "GatewayConfig":
        macs = _split_csv(_first_env("GATEWAY_DESKTOP_MACS", "WAKE_DESKTOP_MACS"))
        broadcasts = _split_csv(_first_env("GATEWAY_BROADCAST_ADDRS", "WAKE_BROADCAST_ADDRS")) or [
            "255.255.255.255"
        ]
        desktop_ip = _first_env("GATEWAY_DESKTOP_IP", "WAKE_DESKTOP_IP") or None
        if desktop_ip and desktop_ip not in broadcasts:
            broadcasts.append(desktop_ip)
        token = _first_env("GATEWAY_TOKEN", "WAKE_TOKEN") or None
        state_raw = _first_env("GATEWAY_STATE_DIR", "WAKE_STATE_DIR")
        state_dir = (
            Path(state_raw).expanduser()
            if state_raw
            else Path.home() / ".local" / "state" / "agent-tunnel-gateway"
        )
        client_dist_raw = _first_env("GATEWAY_CLIENT_DIST_DIR")
        return cls(
            bind_host=_first_env("GATEWAY_BIND_HOST", "WAKE_BIND_HOST") or "127.0.0.1",
            bind_port=_to_int(_first_env("GATEWAY_BIND_PORT", "WAKE_BIND_PORT") or None, 8787),
            upstream_url=_first_env("GATEWAY_UPSTREAM_URL"),
            public_url=_first_env("GATEWAY_PUBLIC_URL"),
            desktop_macs=macs,
            broadcast_addrs=broadcasts,
            desktop_ip=desktop_ip,
            wol_port=_to_int(_first_env("GATEWAY_WOL_PORT", "WAKE_WOL_PORT") or None, 9),
            allowed_origins=_split_csv(_first_env("GATEWAY_ALLOWED_ORIGINS", "WAKE_ALLOWED_ORIGINS")),
            allowed_logins=_split_csv(_first_env("GATEWAY_ALLOWED_LOGINS", "WAKE_ALLOWED_LOGINS")),
            require_tailscale_header=_to_bool(
                _first_env("GATEWAY_REQUIRE_TAILSCALE_HEADER", "WAKE_REQUIRE_TAILSCALE_HEADER") or None,
                True,
            ),
            gateway_token=token,
            wake_on_app_open=_to_bool(_first_env("GATEWAY_WAKE_ON_APP_OPEN") or None, False),
            wake_timeout_sec=_to_float(_first_env("GATEWAY_WAKE_TIMEOUT_SEC") or None, 90.0),
            wol_cooldown_sec=_to_float(_first_env("GATEWAY_WOL_COOLDOWN_SEC", "WAKE_COOLDOWN_SEC") or None, 2.0),
            wol_burst_repeats=_to_int(_first_env("GATEWAY_WOL_BURST_REPEATS", "WAKE_BURST_REPEATS") or None, 3),
            wol_burst_interval_sec=_to_float(_first_env("GATEWAY_WOL_BURST_INTERVAL_SEC", "WAKE_BURST_INTERVAL_SEC") or None, 1.2),
            wol_retry_interval_sec=_to_float(_first_env("GATEWAY_WOL_RETRY_INTERVAL_SEC") or None, 10.0),
            health_probe_interval_sec=_to_float(_first_env("GATEWAY_HEALTH_PROBE_INTERVAL_SEC") or None, 1.5),
            state_dir=state_dir,
            client_dist_dir=Path(client_dist_raw).expanduser() if client_dist_raw else None,
            ntfy_base_url=_first_env("GATEWAY_NTFY_BASE_URL") or None,
            storage_public_url=_first_env("GATEWAY_STORAGE_PUBLIC_URL"),
            storage_lan_url=_first_env("GATEWAY_STORAGE_LAN_URL"),
            storage_secret=_first_env("GATEWAY_STORAGE_SECRET"),
            storage_presign_ttl_sec=_to_int(_first_env("GATEWAY_STORAGE_PRESIGN_TTL_SEC") or None, 3600),
            storage_max_upload_mb=_to_int(_first_env("GATEWAY_STORAGE_MAX_UPLOAD_MB") or None, 500),
        )
