"""Runtime configuration for agent-tunnel server — self-contained & centralized-TOML aware."""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any

from pydantic import AliasChoices, Field, model_validator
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
    if "deepseek" in m:
        return "deepseek"
    if "glimmer" in m:
        return "glimmer"
    if "qwen" in m:
        return "qwen4"
    slug = re.sub(r"[^a-z0-9_-]+", "-", m).strip("-_")[:32].strip("-_")
    return slug or "local"


def local_agent_label_for_model(model: str) -> str:
    """Human display label for the local-GPU worker, derived from the same model.

    e.g. ``Qwen4-35B-A3B`` -> ``Qwen 4``, ``Muse-Glimmer-1.5-30B-Uncensored`` ->
    ``Glimmer``, ``DeepSeek-V4.1-Flash-1214`` -> ``DeepSeek``. Falls back to a
    title-cased slug for any other model.
    """
    m = (model or "").strip().lower()
    if "deepseek" in m:
        return "DeepSeek"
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


def _load_central_toml_defaults() -> dict[str, Any]:
    """Load centralized `agent-tunnel.toml` defaults via unified `config/loader.py`."""
    cfg_path = _discover_central_toml()
    if not cfg_path:
        return {}
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    try:
        from config.loader import load_central_config, resolve_server_settings

        raw = load_central_config(cfg_path)
        if not isinstance(raw, dict) or not raw:
            return {}
        out = resolve_server_settings(raw, repo_root=cfg_path.parent)
    except Exception:
        return {}

    if isinstance(out.get("registered_repos"), list):
        out["registered_repos"] = [Path(str(p)) for p in out["registered_repos"] if str(p).strip()]
    if out.get("home_dir"):
        out["home_dir"] = Path(str(out["home_dir"]))
    if out.get("power_vram_tmpfs_path"):
        out["power_vram_tmpfs_path"] = Path(str(out["power_vram_tmpfs_path"]))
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

    # Centralized self-contained runtime root (AGENT_TUNNEL_HOME > [server].state_dir > <repo>/.state)
    home_dir: Path = Field(
        default_factory=lambda: PROJECT_ROOT / ".state",
        validation_alias=AliasChoices("home_dir", "AGENT_TUNNEL_HOME", "AGENT_TUNNEL_HOME_DIR"),
    )
    data_dir: Path | None = None
    runtime_dir: Path | None = None
    registered_repos: list[Path] = Field(default_factory=list)

    # Optional external OpenAI-compatible LLM endpoint (Strata, llama.cpp, vLLM, Ollama, remote GPU host)
    # Leave empty/None to run server/ completely orthogonal to any local or external LLM.
    llm_backend: str = "llama"
    local_agent_provider: str = "opencode"
    llama_server_url: str | None = None
    llama_api_key: str | None = None
    llama_model_name: str = "Qwen4-35B-A3B"
    llama_context_limit: int = 1048576
    llama_slot_isolation: bool = True
    llama_slot0_reasoning_effort: str = "low"
    llama_slot0_timeout_sec: float = 120.0
    llama_slot0_enabled: bool = True
    llama_slot0_visualize_enabled: bool | None = None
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
    dsh_bin: str = Field(
        default_factory=lambda: _detect_bin(
            "dsh",
            [
                PROJECT_ROOT / ".state" / "bin" / "dsh",
                PROJECT_ROOT / ".state" / "dsh" / "node_modules" / ".bin" / "dsh",
                Path.home() / ".local" / "bin" / "dsh",
            ],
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
    power_lock_grace_sec: int = 300
    power_approval_grace_sec: int = 900
    power_min_sleep_window_sec: int = 180
    power_rtc_lead_sec: int = 45
    power_rtc_wakealarm_path: Path = Path("/sys/class/rtc/rtc0/wakealarm")
    power_vram_tmpfs_path: Path = Path("/run/nvidia-vram")
    power_vram_ram_headroom_gib: float = 8.0
    power_strata_unload_on_sleep: bool = True
    power_strata_reload_on_wake: bool = False
    power_strata_unload_wait_sec: float = 20.0
    power_check_local_activity: bool = True
    power_poll_interval_sec: float = 15.0
    wake_service_url: str | None = None
    wake_service_token: str | None = None
    wake_service_sync_url: str | None = None
    gateway_base_url: str | None = None
    gateway_token: str | None = None
    notification_public_base_url: str | None = None

    # Dedicated 4th-tier media storage node (`storage/` Rust binary on Linux Surface Book)
    storage_enabled: bool = False
    storage_public_url: str = ""
    storage_lan_url: str = ""
    storage_secret: str = ""
    storage_presign_ttl_sec: int = 3600
    storage_max_upload_mb: int = 500
    local_llm_vision: bool = False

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

        # Prefer local CLI binaries inside the resolved state_dir (e.g. ~/.local/state/agent-tunnel/bin)
        # when the configured value is a bare name, missing from disk, or still points to legacy <repo>/.state.
        legacy_state = (PROJECT_ROOT / ".state").resolve()

        def _prefer_state_bin(current: str, name: str, rel_candidates: list[str]) -> str:
            cur = (current or "").strip()
            cur_path = Path(cur).expanduser() if (cur and cur != name) else None
            points_to_legacy = False
            if cur_path is not None and root != legacy_state:
                try:
                    cur_path.resolve().relative_to(legacy_state)
                    points_to_legacy = True
                except ValueError:
                    points_to_legacy = False
            if cur_path is not None and cur_path.is_file() and not points_to_legacy:
                return cur
            for rel in rel_candidates:
                cand = root / rel
                if cand.is_file():
                    return str(cand)
            return cur or name

        self.opencode_bin = _prefer_state_bin(self.opencode_bin, "opencode", ["bin/opencode"])
        self.dsh_bin = _prefer_state_bin(
            self.dsh_bin, "dsh", ["bin/dsh", "dsh/node_modules/.bin/dsh"]
        )
        return self

    @property
    def llm_configured(self) -> bool:
        return bool(self.llama_server_url and self.llama_server_url.strip())

    @property
    def is_strata_backend(self) -> bool:
        """True when `[llm].backend` is configured for Strata."""
        return (self.llm_backend or "").strip().lower() == "strata"

    @property
    def llm_root_url(self) -> str | None:
        """Base HTTP URL for non-`/v1` LLM lifecycle/health endpoints (`/health`, `/props`, `/unload`, `/load`)."""
        raw = (self.llama_server_url or "").strip().rstrip("/")
        if not raw:
            return None
        if raw.endswith("/v1"):
            raw = raw[:-3].rstrip("/")
        return raw

    def llm_auth_headers(self, *, json_body: bool = False) -> dict[str, str]:
        """Standard headers for calling the configured local/external LLM HTTP endpoint."""
        headers: dict[str, str] = {}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.llama_api_key:
            headers["Authorization"] = f"Bearer {self.llama_api_key}"
        return headers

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
    def effective_local_provider(self) -> str:
        """Active local-GPU ACP provider id ('dsh' or 'opencode')."""
        raw = (self.local_agent_provider or "opencode").strip().lower()
        return raw if raw in ("dsh", "opencode") else "opencode"

    @property
    def effective_slot0_visualize_enabled(self) -> bool:
        """Whether automatic post-turn Slot-0 HTML synthesis runs.

        On single-slot Strata (`slot_isolation=False`), background Visualize HTML synthesis
        would contend with interactive worker turns on the single slot; default to False
        there while keeping short Slot-0 helpers (titles, gate risk, decision chips) active
        and letting agents update Visualize directly via `board_update_visualize`.
        """
        if self.llama_slot0_visualize_enabled is not None:
            return bool(self.llama_slot0_visualize_enabled)
        if self.is_strata_backend and not self.llama_slot_isolation:
            return False
        return True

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
    def storage_admin_url(self) -> str:
        return (self.storage_lan_url or self.storage_public_url or "").strip().rstrip("/")

    @property
    def storage_configured(self) -> bool:
        return bool(self.storage_enabled and self.storage_admin_url and self.storage_secret.strip())

    @property
    def media_dir(self) -> Path:
        return self.effective_data_dir / "files"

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
        self.media_dir.mkdir(parents=True, exist_ok=True)
        self.visualizations_dir.mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
