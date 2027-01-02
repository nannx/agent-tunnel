"""First-party JSON-RPC 2.0 ACP driver for `opencode acp` backed by any OpenAI-compatible LLM."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.config import Settings
from backend.drivers.acp_driver import AcpDriver


class OpenCodeAcpDriver(AcpDriver):
    """Drives `opencode acp` over bidirectional JSON-RPC 2.0 stdio with isolated XDG state."""

    def __init__(
        self,
        *,
        opencode_bin: str,
        state_dir: Path,
        llama_server_url: str,
        llama_api_key: str = "local-llama-key",
        model: str | None = None,
        context_limit: int = 1048576,
        extra_args: list[str] | None = None,
        settings: Settings | None = None,
        **kwargs: Any,
    ) -> None:
        # Model source: explicit arg (registry passes AgentSpec.model or
        # Settings.llama_model_name) > Settings > last-resort Qwen4 default.
        self.model = model or (settings.local_agent_model if settings else "Qwen4-35B-A3B")
        self.llm_backend = (settings.llm_backend if settings else "llama") or "llama"
        self.vision_capable = bool(settings.local_llm_vision) if settings else False
        super().__init__(
            command=[opencode_bin, "acp", "--log-level", "warn"],
            extra_args=extra_args,
            strip_proxies=True,
            activity_label=f"Running OpenCode ({self.model})",
            **kwargs,
        )
        self.opencode_bin = opencode_bin
        self.state_dir = state_dir
        self.llama_server_url = llama_server_url.rstrip("/")
        self.llama_api_key = llama_api_key
        self.context_limit = context_limit

    def _build_env(self) -> dict[str, str]:
        opencode_root = self.state_dir / "opencode"
        xdg_dirs = {
            "XDG_CONFIG_HOME": opencode_root / "config",
            "XDG_DATA_HOME": opencode_root / "data",
            "XDG_CACHE_HOME": opencode_root / "cache",
            "XDG_STATE_HOME": opencode_root / "state",
        }
        for d in xdg_dirs.values():
            d.mkdir(parents=True, exist_ok=True)

        inline_config: dict[str, Any] = {
            "$schema": "https://opencode.ai/config.json",
            "enabled_providers": ["local-llama"],
            "provider": {
                "local-llama": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Local Strata" if self.llm_backend.strip().lower() == "strata" else "Local llama.cpp",
                    "options": {
                        "baseURL": self.llama_server_url,
                        "apiKey": self.llama_api_key,
                    },
                    "models": {
                        self.model: {
                            "name": f"{self.model} (Local)",
                            "tool_call": True,
                            "reasoning": True,
                            "modalities": {
                                "input": ["text", "image"] if self.vision_capable else ["text"],
                                "output": ["text"],
                            },
                            "limit": {
                                "context": self.context_limit,
                                "output": 16384,
                            },
                        }
                    },
                }
            },
            "model": f"local-llama/{self.model}",
            "permission": {
                "bash": "allow" if self.yolo_mode else "ask",
                "edit": "allow",
            },
        }

        env = super()._build_env()
        for k, v in xdg_dirs.items():
            env[k] = str(v)
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(inline_config)
        return env
