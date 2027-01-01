"""Runtime configuration for agent-tunnel server — self-contained & centralized-TOML aware."""

from __future__ import annotations

import os
import re
import shutil
import tomllib
from pathlib import Path
from typing import Any

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SERVER_ROOT = Path(__file__).resolve().parent.parent


def _resolve_project_root() -> Path:
    parent = SERVER_ROOT.parent
    if (
        (parent / "agent-tunnel.example.toml").is_file()
        or (parent / "agent-tunnel.toml").is_file()
        or (parent / ".state").is_dir()
        or (parent / "client").is_dir()
    ):
        return parent
    return SERVER_ROOT


PROJECT_ROOT = _resolve_project_root()


def _detect_bin(name: str, fallback_paths: list[Path]) -> str:
    found = shutil.which(name)
    if found:
        return found
    for p in fallback_paths:
        if p.is_file():
            return str(p)
    return name


def local_agent_id_for_model(model: str) -> str:
    """Canonical chat/agent id for the local-GPU (opencode) worker, derived from the
    configured llama model so UI labels follow the model, not a stale preset name.

    e.g. ``Qwen4-35B-A3B`` -> ``qwen4``, ``Muse-Glimmer-1.5-30B-Uncensored`` -> ``glimmer``.
    This is the *only* place the mapping lives: ``agent-tunnel llm use <profile>``
    changes ``[llm].model`` -> ``Settings.llama_model_name`` -> this id (on server
    restart), and presets / provider metadata / MCP hints all derive from it.
    """
    m = (model or "").strip().lower()
    if "glimmer" in m:
        return "glimmer"
    if "qwen" in m:
        return "qwen4"
    slug = re.sub(r"[^a-z0-9_-]+", "-", m).strip("-_")[:32].strip("-_")
    return slug or "local"


def local_agent_label_for_model(model: str) -> str:
    """Human display label for the local-GPU worker, derived from the same model.

    e.g. ``Qwen4-35B-A3B`` -> ``Qwen 4``, ``Muse-Glimmer-1.5-30B-Uncensored`` ->
    ``Glimmer``. Falls back to a title-cased slug for any other model.
    """
    m = (model or "").strip().lower()
    if "glimmer" in m:
        return "Glimmer"
    if "qwen4" in m:
        return "Qwen 4"
    if "qwen" in m:
        return "Qwen"
    slug = re.sub(r"[^a-z0-9_-]+", "-", m).strip("-_")
    if not slug:
        return "Local"
    return " ".join(part.capitalize() for part in re.split(r"[-_]+", slug) if part)


def is_slot0_author(author: str) -> bool:
    """True for Slot-0 (llama) generated Visualize revisions: ``<local-agent-id>-slot0``."""
    return bool(author) and author.endswith("-slot0")


def _discover_central_toml() -> Path | None:
    if "AGENT_TUNNEL_CONFIG" in os.environ:
        explicit = os.environ.get("AGENT_TUNNEL_CONFIG", "").strip()
        if not explicit or explicit.lower() in ("none", "false", "0"):
            return None
        p = Path(explicit).expanduser()
        return p.resolve() if p.is_file() else None
    candidates: list[Path] = [PROJECT_ROOT / "agent-tunnel.toml"]
    if SERVER_ROOT != PROJECT_ROOT:
        candidates.append(SERVER_ROOT / "agent-tunnel.toml")
    for p in candidates:
        if p.is_file():
            return p.resolve()
    return None


try:
    from config.loader import _merged_gateway_section, derive_gateway_base_url
except ImportError:  # standalone server install without monorepo config/ package
    def _merged_gateway_section(cfg: dict[str, Any]) -> dict[str, Any]:
        hook = cfg.get("hook") if isinstance(cfg.get("hook"), dict) else {}
        gw = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
        if not gw:
            return dict(hook)
        merged = dict(hook)
        merged.update(gw)
        if "enabled" in gw and "gateway_enabled" not in gw:
            merged["gateway_enabled"] = bool(gw["enabled"])
        return merged

    def derive_gateway_base_url(hook: dict[str, Any]) -> str:
        gw = str(hook.get("gateway_url") or "").strip()
        if gw:
            return gw.rstrip("/")
        if hook.get("gateway_enabled"):
            pub = str(hook.get("public_url") or "").strip().rstrip("/")
            if pub.endswith("/wake"):
                return pub[: -len("/wake")].rstrip("/")
            return pub
        return ""


def _load_central_toml_defaults() -> dict[str, Any]:
    """Load centralized `agent-tunnel.toml` defaults (lowest precedence; env & .env override)."""
    cfg_path = _discover_central_toml()
    if not cfg_path:
        return {}
    try:
        with cfg_path.open("rb") as f:
            raw = tomllib.load(f)
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}

    net = raw.get("network") or {}
    srv = raw.get("server") or {}
    llm = raw.get("llm") or {}
    pwr = srv.get("power") or {}
    hook = raw.get("hook") or {}
    cli = raw.get("client") or {}

    out: dict[str, Any] = {}

    def put(field_name: str, val: Any) -> None:
        if val is None:
            return
        if isinstance(val, str) and not val.strip():
            return
        out[field_name] = val

    login = str(net.get("tailnet_login") or "").strip()
    if login:
        out["allowed_tailscale_logins"] = [login]

    put("bind_host", srv.get("bind_host"))
    put("bind_port", srv.get("bind_port"))
    put("public_base_url", srv.get("public_url"))
    if "require_tailscale_header" in srv:
        out["require_tailscale_header"] = bool(srv["require_tailscale_header"])
    if "dev_local_bypass" in srv:
        out["dev_local_bypass"] = bool(srv["dev_local_bypass"])
    put("agy_bin", srv.get("agy_bin"))
    put("codex_bin", srv.get("codex_bin"))
    put("opencode_bin", srv.get("opencode_bin"))
    put("ntfy_base_url", srv.get("ntfy_base_url"))
    put("ntfy_topic", srv.get("ntfy_topic"))
    if isinstance(raw.get("agents"), dict) and raw["agents"]:
        out["custom_agents"] = raw["agents"]

    if isinstance(llm, dict) and llm:
        if llm.get("enabled", True) and str(llm.get("base_url") or "").strip():
            model_key = str(llm.get("model") or "").strip()
            models_map = llm.get("models") if isinstance(llm.get("models"), dict) else {}
            profile: dict[str, Any] = {}
            if model_key and isinstance(models_map.get(model_key), dict):
                profile = dict(models_map[model_key])
            elif model_key:
                for prof in models_map.values():
                    if isinstance(prof, dict) and str(prof.get("alias") or "").strip() == model_key:
                        profile = dict(prof)
                        break
            put("llama_server_url", llm.get("base_url"))
            put("llama_api_key", llm.get("api_key"))
            put("llama_model_name", profile.get("alias") or llm.get("model"))
            put("llama_context_limit", profile.get("context_limit") or llm.get("context_limit"))
            if "slot_isolation" in llm:
                out["llama_slot_isolation"] = bool(llm["slot_isolation"])
            if "slot0_enabled" in llm:
                out["llama_slot0_enabled"] = bool(llm["slot0_enabled"])
            put(
                "llama_slot0_reasoning_effort",
                profile.get("slot0_reasoning_effort") or llm.get("slot0_reasoning_effort"),
            )
            if "slot0_legacy_a2ui_hydrators" in llm:
                out["llama_slot0_legacy_a2ui_hydrators"] = bool(llm["slot0_legacy_a2ui_hydrators"])
            put("llama_worker_slot_id", llm.get("worker_slot_id"))
            put(
                "llama_worker_reasoning_effort",
                profile.get("worker_reasoning_effort") or llm.get("worker_reasoning_effort"),
            )
        else:
            out["llama_server_url"] = ""
            out["llama_slot0_enabled"] = False
    elif srv.get("llama_server_url"):
        put("llama_server_url", srv.get("llama_server_url"))
    if isinstance(srv.get("registered_repos"), list):
        out["registered_repos"] = [Path(str(p)) for p in srv["registered_repos"] if str(p).strip()]

    cors: list[str] = []
    if isinstance(srv.get("allowed_cors_origins"), list):
        cors.extend(str(x).strip().rstrip("/") for x in srv["allowed_cors_origins"] if str(x).strip())
    cli_pub = str(cli.get("public_url") or "").strip().rstrip("/")
    if cli_pub and cli_pub not in cors:
        cors.append(cli_pub)
    if cors:
        out["allowed_cors_origins"] = cors

    if "auto_sleep_enabled" in pwr:
        out["power_auto_sleep_enabled"] = bool(pwr["auto_sleep_enabled"])
    put("power_idle_timeout_sec", pwr.get("idle_timeout_sec"))
    put("power_wake_grace_sec", pwr.get("wake_grace_sec"))
    put("power_approval_grace_sec", pwr.get("approval_grace_sec"))
    put("power_min_sleep_window_sec", pwr.get("min_sleep_window_sec"))
    put("power_rtc_lead_sec", pwr.get("rtc_lead_sec"))
    if pwr.get("vram_tmpfs_path"):
        out["power_vram_tmpfs_path"] = Path(str(pwr["vram_tmpfs_path"]))
    put("power_vram_ram_headroom_gib", pwr.get("vram_ram_headroom_gib"))
    if "check_local_activity" in pwr:
        out["power_check_local_activity"] = bool(pwr["check_local_activity"])

    gw_sec = _merged_gateway_section(raw)
    if gw_sec.get("enabled", True):
        gw_base = derive_gateway_base_url(gw_sec)
        wake_url = hook.get("public_url") or (f"{gw_base}/wake" if gw_base else None)
        put("wake_service_url", wake_url)
        put("wake_service_token", gw_sec.get("token") or gw_sec.get("wake_token"))

    if gw_sec.get("enabled", True) and gw_sec.get("gateway_enabled", False):
        gateway_base = derive_gateway_base_url(gw_sec)
        if gateway_base:
            out["gateway_base_url"] = gateway_base
            out["notification_public_base_url"] = gateway_base
        put("gateway_token", gw_sec.get("token") or gw_sec.get("wake_token"))
        if str(gw_sec.get("ntfy_base_url") or "").strip():
            out["ntfy_base_url"] = str(gw_sec.get("ntfy_base_url")).strip()

    return out


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AGENT_TUNNEL_",
        env_file=(str(PROJECT_ROOT / ".env"), str(SERVER_ROOT / ".env")),
        extra="ignore",
    )

    # Edge / Tailscale gateway
    bind_host: str = "127.0.0.1"
    bind_port: int = 8443
    public_base_url: str = "https://localhost:8443"
    require_tailscale_header: bool = True
    allowed_tailscale_logins: list[str] = Field(default_factory=list)
    allowed_cors_origins: list[str] = Field(default_factory=list)
    dev_local_bypass: bool = False

    # Centralized self-contained runtime root (defaults to <repo>/.state or <server>/.state)
    home_dir: Path = Field(default_factory=lambda: PROJECT_ROOT / ".state")
    data_dir: Path | None = None
    runtime_dir: Path | None = None
    registered_repos: list[Path] = Field(default_factory=list)

    # Optional external OpenAI-compatible LLM endpoint (llama.cpp, vLLM, Ollama, remote GPU host)
    # Leave empty/None to run server/ completely orthogonal to any local or external LLM.
    llama_server_url: str | None = None
    llama_api_key: str | None = None
    llama_model_name: str = "Qwen4-35B-A3B"
    llama_context_limit: int = 1048576
    llama_slot_isolation: bool = True
    llama_slot0_reasoning_effort: str = "low"
    llama_slot0_timeout_sec: float = 120.0
    llama_slot0_enabled: bool = True
    llama_slot0_legacy_a2ui_hydrators: bool = False
    max_concurrent_local_agents: int = 1
    llama_worker_slot_id: int = 1
    llama_worker_reasoning_effort: str = "xhigh"
    llama_worker_use_relay: bool = True

    # Self-hosted ntfy notifications
    ntfy_base_url: str = "http://127.0.0.1:2586"
    ntfy_topic: str = "agent-tunnel"
    ntfy_enabled: bool = True

    # First-party subprocess binaries (auto-detect common Linux install locations)
    agy_bin: str = Field(
        default_factory=lambda: _detect_bin("agy", [Path.home() / ".local" / "bin" / "agy"])
    )
    codex_bin: str = Field(
        default_factory=lambda: _detect_bin(
            "codex",
            [Path("/usr/lib/chatgpt/resources/codex"), Path.home() / ".local" / "bin" / "codex"],
        )
    )
    opencode_bin: str = Field(
        default_factory=lambda: _detect_bin(
            "opencode",
            [PROJECT_ROOT / ".state" / "bin" / "opencode", Path.home() / ".local" / "bin" / "opencode"],
        )
    )
    # Declarative custom ACP agents from `[agents.<id>]` in agent-tunnel.toml
    custom_agents: dict[str, dict[str, Any]] = Field(default_factory=dict)
    gh_bin: str = "gh"
    git_bin: str = "git"

    # Optional static client bundle path (server runs cleanly API-only if client is deployed elsewhere)
    client_dist_dir: Path | None = None

    # Provider token/quota dashboard probing & caching
    quota_cache_ttl_sec: float = 60.0
    quota_probe_timeout_sec: float = 12.0

    # Sleep-on-Idle & Wake-on-Message (hook/ Pi /wake + RAM-tmpfs warm VRAM)
    power_auto_sleep_enabled: bool = False
    power_idle_timeout_sec: int = 1800
    power_wake_grace_sec: int = 180
    power_approval_grace_sec: int = 900
    power_min_sleep_window_sec: int = 180
    power_rtc_lead_sec: int = 45
    power_rtc_wakealarm_path: Path = Path("/sys/class/rtc/rtc0/wakealarm")
    power_vram_tmpfs_path: Path = Path("/run/nvidia-vram")
    power_vram_ram_headroom_gib: float = 8.0
    power_check_local_activity: bool = True
    power_poll_interval_sec: float = 15.0
    wake_service_url: str | None = None
    wake_service_token: str | None = None
    wake_service_sync_url: str | None = None
    gateway_base_url: str | None = None
    gateway_token: str | None = None
    notification_public_base_url: str | None = None

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls,
        init_settings,
        env_settings,
        dotenv_settings,
        file_secret_settings,
    ):
        """Precedence: explicit init kwargs > env vars > .env > centralized agent-tunnel.toml > defaults."""
        return (
            init_settings,
            env_settings,
            dotenv_settings,
            _load_central_toml_defaults,
            file_secret_settings,
        )

    @model_validator(mode="after")
    def _resolve_centralized_dirs(self) -> "Settings":
        root = self.home_dir.expanduser().resolve()
        self.home_dir = root
        if self.data_dir is None:
            self.data_dir = root
        else:
            self.data_dir = self.data_dir.expanduser().resolve()
        if self.runtime_dir is None:
            self.runtime_dir = self.data_dir / "run"
        else:
            self.runtime_dir = self.runtime_dir.expanduser().resolve()
        if self.client_dist_dir is None:
            self.client_dist_dir = (PROJECT_ROOT / "client" / "dist").resolve()
        else:
            self.client_dist_dir = self.client_dist_dir.expanduser().resolve()
        return self

    @property
    def llm_configured(self) -> bool:
        return bool(self.llama_server_url and self.llama_server_url.strip())

    @property
    def local_agent_id(self) -> str:
        """Chat/agent id for the local-GPU worker (``@qwen4`` / ``@glimmer`` …)."""
        return local_agent_id_for_model(self.llama_model_name)

    @property
    def local_agent_label(self) -> str:
        """Human display label for the local-GPU worker (``Qwen 4`` / ``Glimmer`` …)."""
        return local_agent_label_for_model(self.llama_model_name)

    @property
    def local_agent_model(self) -> str:
        """Configured llama model alias for the local-GPU worker (single source)."""
        return self.llama_model_name or "local"

    @property
    def effective_notification_base_url(self) -> str:
        """Canonical base URL for ntfy click/action links: explicit override -> 24/7 gateway -> public server."""
        return (
            self.notification_public_base_url
            or self.gateway_base_url
            or self.public_base_url
        ).rstrip("/")

    @property
    def local_agent_slot0_author(self) -> str:
        """Visualize author marker for Slot-0 revisions (``qwen4-slot0`` / ``glimmer-slot0``)."""
        return f"{self.local_agent_id}-slot0"

    @property
    def effective_client_dist_dir(self) -> Path:
        assert self.client_dist_dir is not None
        return self.client_dist_dir

    @property
    def effective_data_dir(self) -> Path:
        assert self.data_dir is not None
        return self.data_dir

    @property
    def effective_runtime_dir(self) -> Path:
        assert self.runtime_dir is not None
        return self.runtime_dir

    @property
    def db_path(self) -> Path:
        return self.effective_data_dir / "agent_tunnel.db"

    @property
    def worktrees_dir(self) -> Path:
        return self.effective_data_dir / "worktrees"

    @property
    def scratch_dir(self) -> Path:
        return self.effective_data_dir / "scratch"

    @property
    def artifacts_dir(self) -> Path:
        return self.effective_data_dir / "artifacts"

    @property
    def visualizations_dir(self) -> Path:
        return self.effective_data_dir / "visualizations"

    @property
    def logs_dir(self) -> Path:
        return self.effective_data_dir / "logs"

    def ensure_dirs(self) -> None:
        self.effective_data_dir.mkdir(parents=True, exist_ok=True)
        self.effective_runtime_dir.mkdir(parents=True, exist_ok=True)
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.visualizations_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
