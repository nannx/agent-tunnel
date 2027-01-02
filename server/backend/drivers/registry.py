"""Pluggable agent driver registry supporting built-ins and zero-code TOML ACP agents."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from backend.config import Settings
from backend.drivers.acp_driver import AcpDriver
from backend.drivers.agy_acp_driver import AgyAcpDriver
from backend.drivers.base import AgentDriver, DriverEvent
from backend.drivers.codex_driver import CodexAppServerDriver
from backend.drivers.dsh_acp_driver import DshAcpDriver
from backend.drivers.opencode_acp_driver import OpenCodeAcpDriver
from backend.models import AgentRecord, CustomAgentSpec, ProviderDescriptor, SessionRecord


@dataclass
class DriverContext:
    """All inputs a provider factory needs to instantiate an isolated AgentDriver."""

    settings: Settings
    session: SessionRecord
    agent: AgentRecord
    mcp_url: str
    mcp_token: str
    on_event: Callable[[DriverEvent], Awaitable[None]]
    llama_worker_relay_url: str | None = None
    llama_worker_relay_token: str | None = None

    @property
    def common_kwargs(self) -> dict[str, Any]:
        return {
            "session_id": self.session.id,
            "agent_id": self.agent.id,
            "worktree_path": Path(self.agent.worktree_path),
            "mcp_url": self.mcp_url,
            "mcp_token": self.mcp_token,
            "on_event": self.on_event,
            "yolo_mode": bool(self.session.yolo_mode),
        }

    @property
    def session_viz_dir(self) -> Path:
        return self.settings.visualizations_dir / self.session.id

    @property
    def session_media_dir(self) -> Path:
        return self.settings.media_dir / self.session.id

    @property
    def session_outbox_dir(self) -> Path:
        d = self.session_media_dir / "outbox"
        d.mkdir(parents=True, exist_ok=True)
        return d

    @property
    def session_allowed_roots(self) -> list[Path]:
        return [self.session_viz_dir, self.session_media_dir]

    @property
    def session_env_overrides(self) -> dict[str, str]:
        return {"AGENT_TUNNEL_OUTPUT_DIR": str(self.session_outbox_dir)}

    @property
    def _using_worker_relay(self) -> bool:
        return bool(self.settings.llama_worker_use_relay and self.llama_worker_relay_url)

    @property
    def worker_llm_url(self) -> str:
        if self._using_worker_relay and self.llama_worker_relay_url:
            return self.llama_worker_relay_url
        return self.settings.llama_server_url or ""

    @property
    def worker_llm_api_key(self) -> str:
        if self._using_worker_relay and self.llama_worker_relay_token:
            return self.llama_worker_relay_token
        return self.settings.llama_api_key or "external-llm-key"


@dataclass
class DriverSpec:
    """Declarative metadata + factory for one registered agent provider."""

    id: str
    display_name: str
    factory: Callable[[DriverContext], AgentDriver]
    description: str = ""
    local_gpu: bool = False
    requires_llm: bool = False
    accent: str = "slate"
    builtin: bool = True


class DriverRegistry:
    """Central registry for built-in and user-configured (`[agents.<id>]`) agent drivers."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._specs: dict[str, DriverSpec] = {}
        self._register_builtins()
        self._register_custom_agents(settings.custom_agents)

    def register(self, spec: DriverSpec) -> None:
        self._specs[spec.id] = spec

    def get(self, provider_id: str) -> DriverSpec | None:
        return self._specs.get(provider_id)

    def is_local_gpu(self, provider_id: str) -> bool:
        spec = self._specs.get(provider_id)
        return bool(spec and spec.local_gpu)

    def create_driver(self, ctx: DriverContext) -> AgentDriver:
        spec = self._specs.get(ctx.agent.provider)
        if spec is None:
            known = ", ".join(sorted(self._specs))
            raise ValueError(f"Unknown provider '{ctx.agent.provider}' (registered: {known})")
        if spec.requires_llm and not self.settings.llm_configured:
            raise ValueError(
                f"Provider '{spec.id}' requires an external LLM endpoint "
                "(configure [llm].base_url in agent-tunnel.toml or AGENT_TUNNEL_LLAMA_SERVER_URL)"
            )
        return spec.factory(ctx)

    def list_providers(self) -> list[ProviderDescriptor]:
        out: list[ProviderDescriptor] = []
        for spec in self._specs.values():
            available = True if not spec.requires_llm else self.settings.llm_configured
            descriptor = ProviderDescriptor(
                id=spec.id,
                display_name=spec.display_name,
                description=spec.description,
                local_gpu=spec.local_gpu,
                requires_llm=spec.requires_llm,
                available=available,
                accent=spec.accent,
                builtin=spec.builtin,
            )
            if spec.id == self.settings.effective_local_provider:
                # Single source of truth: Settings.llama_model_name (set by
                # [llm].model / `agent-tunnel llm use`). Frontend add-agent
                # labels + preset labels read these, never hard-code qwen4/glimmer.
                descriptor.default_agent_id = self.settings.local_agent_id
                descriptor.default_agent_label = self.settings.local_agent_label
                descriptor.default_model = self.settings.local_agent_model
            out.append(descriptor)
        return out

    def _register_builtins(self) -> None:
        self.register(
            DriverSpec(
                id="agy",
                display_name="Antigravity",
                description="First-party Antigravity ACP agent",
                local_gpu=False,
                requires_llm=False,
                accent="emerald",
                factory=lambda ctx: AgyAcpDriver(
                    agy_bin=ctx.settings.agy_bin,
                    extra_allowed_roots=ctx.session_allowed_roots,
                    env_overrides=ctx.session_env_overrides,
                    **ctx.common_kwargs,
                ),
            )
        )
        self.register(
            DriverSpec(
                id="codex",
                display_name="Codex",
                description="OpenAI Codex app-server agent",
                local_gpu=False,
                requires_llm=False,
                accent="amber",
                factory=lambda ctx: CodexAppServerDriver(
                    codex_bin=ctx.settings.codex_bin,
                    model=ctx.agent.model,
                    extra_allowed_roots=ctx.session_allowed_roots,
                    env_overrides=ctx.session_env_overrides,
                    **ctx.common_kwargs,
                ),
            )
        )
        self.register(
            DriverSpec(
                id="dsh",
                display_name="DeepSeek Harness",
                description="DeepSeek Harness (dsh) ACP coding agent",
                local_gpu=True,
                requires_llm=True,
                accent="indigo",
                factory=lambda ctx: DshAcpDriver(
                    dsh_bin=ctx.settings.dsh_bin,
                    state_dir=ctx.settings.effective_data_dir,
                    llama_server_url=ctx.worker_llm_url,
                    llama_api_key=ctx.worker_llm_api_key,
                    model=ctx.agent.model or ctx.settings.llama_model_name,
                    reasoning_effort=ctx.agent.effort or ctx.settings.llama_worker_reasoning_effort,
                    settings=ctx.settings,
                    context_limit=ctx.settings.llama_context_limit,
                    extra_allowed_roots=ctx.session_allowed_roots,
                    env_overrides=ctx.session_env_overrides,
                    **ctx.common_kwargs,
                ),
            )
        )
        self.register(
            DriverSpec(
                id="opencode",
                display_name="OpenCode",
                description="Local/external OpenAI-compatible ACP coding agent",
                local_gpu=True,
                requires_llm=True,
                accent="violet",
                factory=lambda ctx: OpenCodeAcpDriver(
                    opencode_bin=ctx.settings.opencode_bin,
                    state_dir=ctx.settings.effective_data_dir,
                    llama_server_url=ctx.worker_llm_url,
                    llama_api_key=ctx.worker_llm_api_key,
                    model=ctx.agent.model or ctx.settings.llama_model_name,
                    settings=ctx.settings,
                    context_limit=ctx.settings.llama_context_limit,
                    extra_allowed_roots=ctx.session_allowed_roots,
                    env_overrides=ctx.session_env_overrides,
                    **ctx.common_kwargs,
                ),
            )
        )

    def _register_custom_agents(self, raw_agents: dict[str, dict[str, Any]]) -> None:
        for provider_id, raw_cfg in (raw_agents or {}).items():
            if not isinstance(raw_cfg, dict):
                continue
            cfg = CustomAgentSpec.model_validate(raw_cfg)
            display_name = cfg.display_name or provider_id

            def _make_factory(
                _cfg: CustomAgentSpec = cfg, _name: str = display_name
            ) -> Callable[[DriverContext], AgentDriver]:
                def _factory(ctx: DriverContext) -> AgentDriver:
                    cmd = list(_cfg.command)
                    if ctx.session.yolo_mode and _cfg.yolo_args:
                        cmd.extend(_cfg.yolo_args)
                    env = {**ctx.session_env_overrides, **_cfg.env}
                    if _cfg.requires_llm and ctx.worker_llm_url:
                        env.setdefault("OPENAI_BASE_URL", ctx.worker_llm_url)
                        env.setdefault("OPENAI_API_KEY", ctx.worker_llm_api_key)
                    return AcpDriver(
                        command=cmd,
                        env_overrides=env,
                        strip_proxies=_cfg.local_gpu,
                        activity_label=f"Running {_name}",
                        extra_allowed_roots=ctx.session_allowed_roots,
                        **ctx.common_kwargs,
                    )

                return _factory

            self.register(
                DriverSpec(
                    id=provider_id,
                    display_name=display_name,
                    description=cfg.description or f"Custom ACP agent ({provider_id})",
                    local_gpu=cfg.local_gpu,
                    requires_llm=cfg.requires_llm,
                    accent=cfg.accent,
                    builtin=False,
                    factory=_make_factory(),
                )
            )
