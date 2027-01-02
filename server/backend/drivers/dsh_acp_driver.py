"""First-party JSON-RPC 2.0 ACP driver for DeepSeek Harness (`dsh --profile acp`)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
from typing import Any

from backend.config import Settings
from backend.drivers.acp_driver import AcpDriver

_NVM_VER_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def _map_dsh_reasoning_effort(raw: str | None) -> str:
    """Normalize agent-tunnel reasoning_effort values to DeepSeek Harness ACP options."""
    val = (raw or "").strip().lower()
    if not val:
        return "high"
    if val in ("off", "none", "false", "0"):
        return "off"
    if val in ("low", "medium", "high", "max"):
        return val
    if val == "med":
        return "medium"
    if val == "xhigh":
        return "max"
    return "high"


def _preferred_node_bin_dir() -> str | None:
    """Locate a Node 24+ bin directory (e.g. from nvm) so `dsh` works under systemd PATH."""
    nvm_dir = Path(os.environ.get("NVM_DIR") or (Path.home() / ".nvm"))
    versions_root = nvm_dir / "versions" / "node"
    if not versions_root.is_dir():
        return None
    best_ver: tuple[int, int, int] | None = None
    best_bin: Path | None = None
    for child in versions_root.iterdir():
        m = _NVM_VER_RE.match(child.name)
        if not m:
            continue
        ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
        if ver[0] < 24:
            continue
        node_bin = child / "bin" / "node"
        if node_bin.is_file() and (best_ver is None or ver > best_ver):
            best_ver = ver
            best_bin = child / "bin"
    return str(best_bin) if best_bin is not None else None


def _safe_filename_part(val: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(val or "")).strip("._")
    return cleaned or "agent"


def _resolve_node_executable() -> str | None:
    """Return an absolute Node binary path (preferring Node 24+ from nvm, else PATH)."""
    node_dir = _preferred_node_bin_dir()
    if node_dir:
        cand = Path(node_dir) / "node"
        if cand.is_file():
            return str(cand.resolve())
    found = shutil.which("node")
    return str(Path(found).resolve()) if found else None


def _resolve_chrome_executable() -> str | None:
    """Return an installed Chrome/Chromium executable path if present on the host."""
    for candidate in (
        "/usr/bin/google-chrome-stable",
        "/usr/bin/google-chrome",
        "/opt/google/chrome/chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ):
        p = Path(candidate)
        if p.is_file():
            return str(p)
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return str(Path(found).resolve())
    return None


def _build_playwright_mcp_server(state_dir: Path) -> dict[str, Any] | None:
    """Build an ACP v1 stdio McpServer entry for local `@playwright/mcp`, if installed.

    Note: `dsh-acp` requires stdio MCP declarations to omit the `type` field and pass an
    absolute `command` path. Uses an isolated, headless Chrome profile (no user cookies).
    """
    cli_js = state_dir / "playwright-mcp" / "node_modules" / "@playwright" / "mcp" / "cli.js"
    if not cli_js.is_file():
        return None
    node_bin = _resolve_node_executable()
    if not node_bin:
        return None
    output_dir = state_dir / "dsh" / "browser-output"
    output_dir.mkdir(parents=True, exist_ok=True)
    args = [
        str(cli_js.resolve()),
        "--headless",
        "--isolated",
        "--caps",
        "vision",
        "--image-responses",
        "allow",
        "--idle-timeout",
        "300000",
        "--output-dir",
        str(output_dir.resolve()),
    ]
    chrome_exe = _resolve_chrome_executable()
    if chrome_exe:
        args.extend(["--executable-path", chrome_exe])
    else:
        args.extend(["--browser", "chrome"])
    return {
        "name": "browser",
        "command": node_bin,
        "args": args,
        "env": [],
    }


def _build_context7_mcp_server(state_dir: Path) -> dict[str, Any] | None:
    """Build an ACP v1 stdio McpServer entry for local `@upstash/context7-mcp`, if installed."""
    cli_js = state_dir / "context7-mcp" / "node_modules" / "@upstash" / "context7-mcp" / "dist" / "index.js"
    if not cli_js.is_file():
        return None
    node_bin = _resolve_node_executable()
    if not node_bin:
        return None
    return {
        "name": "context7",
        "command": node_bin,
        "args": [str(cli_js.resolve())],
        "env": [],
    }


class DshAcpDriver(AcpDriver):
    """Drives DeepSeek Harness (`dsh --profile acp`) over bidirectional JSON-RPC 2.0 stdio."""

    _driver_label = "dsh-ACP"

    def __init__(
        self,
        *,
        dsh_bin: str,
        state_dir: Path,
        llama_server_url: str,
        llama_api_key: str = "local-llama-key",
        model: str | None = None,
        context_limit: int = 1048576,
        reasoning_effort: str | None = None,
        enable_ptc: bool = True,
        enable_document_tools: bool = True,
        enable_persistent_bash: bool = True,
        enable_browser_mcp: bool = True,
        enable_context7_mcp: bool = True,
        extra_args: list[str] | None = None,
        settings: Settings | None = None,
        **kwargs: Any,
    ) -> None:
        self.model = model or (settings.local_agent_model if settings else "DeepSeek-V4.1-Flash-1214")
        self.llm_backend = (settings.llm_backend if settings else "strata") or "strata"
        self.vision_capable = bool(settings.local_llm_vision) if settings else False
        self.dsh_bin = dsh_bin
        self.state_dir = state_dir
        self.llama_server_url = llama_server_url.rstrip("/")
        self.llama_api_key = llama_api_key
        self.context_limit = int(context_limit)
        self.enable_ptc = bool(enable_ptc)
        self.enable_document_tools = bool(enable_document_tools)
        self.enable_persistent_bash = bool(enable_persistent_bash)
        raw_effort = (
            reasoning_effort
            if reasoning_effort is not None
            else (settings.llama_worker_reasoning_effort if settings else "high")
        )
        self.reasoning_effort = _map_dsh_reasoning_effort(raw_effort)

        sess_part = _safe_filename_part(str(kwargs.get("session_id") or "sess"))
        agent_part = _safe_filename_part(str(kwargs.get("agent_id") or "dsh"))
        self._dsh_root = self.state_dir / "dsh"
        self._dsh_home = self._dsh_root / "home"
        self._patch_path = self._dsh_root / f"patch-{sess_part}-{agent_part}.yml"

        extra_mcp_servers: list[dict[str, Any]] = list(kwargs.pop("extra_mcp_servers", None) or [])
        if enable_browser_mcp and not any(s.get("name") == "browser" for s in extra_mcp_servers):
            browser_srv = _build_playwright_mcp_server(self.state_dir)
            if browser_srv is not None:
                extra_mcp_servers.append(browser_srv)
        if enable_context7_mcp and not any(s.get("name") == "context7" for s in extra_mcp_servers):
            context7_srv = _build_context7_mcp_server(self.state_dir)
            if context7_srv is not None:
                extra_mcp_servers.append(context7_srv)

        super().__init__(
            command=[dsh_bin, "--profile", "acp", "--patch", str(self._patch_path)],
            extra_args=extra_args,
            strip_proxies=True,
            activity_label=f"Running DeepSeek Harness ({self.model})",
            initial_config_options={"reasoning_effort": self.reasoning_effort},
            extra_mcp_servers=extra_mcp_servers,
            **kwargs,
        )

    def _render_patch_yaml(self) -> str:
        provider_display = (
            "Local Strata"
            if self.llm_backend.strip().lower() == "strata"
            else "Local llama.cpp"
        )
        model_id_json = json.dumps(self.model)
        model_name_json = json.dumps(f"{self.model} (Local)")
        base_url_json = json.dumps(self.llama_server_url)
        display_json = json.dumps(provider_display)
        office_out_json = json.dumps(str((self._dsh_home / "office-kit" / "outputs").resolve()))
        input_modalities_yaml = (
            "              - text\n              - image\n"
            if self.vision_capable
            else "              - text\n"
        )
        blocks: list[str] = [
            "- id: session-telemetry-otel\n"
            "  disabled: true\n",
            "- id: llm-pi-ai\n"
            "  config:\n"
            "    providers:\n"
            "      strata-local:\n"
            f"        displayName: {display_json}\n"
            "        apiKeyEnv: STRATA_LOCAL_API_KEY\n"
            "        api: openai-completions\n"
            f"        baseURL: {base_url_json}\n"
            "        compat:\n"
            "          thinkingFormat: deepseek\n"
            "        models:\n"
            f"          - id: {model_id_json}\n"
            f"            name: {model_name_json}\n"
            f"            contextWindow: {self.context_limit}\n"
            "            maxTokens: 16384\n"
            "            input:\n"
            f"{input_modalities_yaml}"
            "            reasoningEfforts:\n"
            "              off:\n"
            "              low: low\n"
            "              medium: medium\n"
            "              high: high\n"
            "              max: max\n",
            "- id: agent-default-model\n"
            "  config:\n"
            "    provider: strata-local\n"
            f"    model: {model_id_json}\n",
            "- id: acp\n"
            "  config:\n"
            "    provider: strata-local\n"
            f"    model: {model_id_json}\n",
        ]

        if self.enable_ptc:
            blocks.append(
                "- id: tool-registry-native\n"
                "  disabled: true\n"
                "\n"
                "- id: tool-registry-ptc\n"
                "  disabled: false\n"
                "  config:\n"
                "    maxSubCallsPerMinute: 1024\n"
                "    maxParallelSubCalls: 10\n"
            )

        if self.enable_persistent_bash:
            blocks.append(
                "- id: tool-bash\n"
                "  disabled: true\n"
            )

        inserts: list[str] = []
        if self.enable_persistent_bash:
            inserts.append(
                "    - id: pty\n"
                "      name: '@deepseek-ai/dsh-terminal'\n"
                "    - id: terminal-bash\n"
                "      name: '@deepseek-ai/dsh-terminal-bash'\n"
                "      config:\n"
                "        timeoutMs: 300000\n"
                "    - id: persistent-bash\n"
                "      name: '@deepseek-ai/dsh-tool-bash-persistent'\n"
                "      config:\n"
                "        timeoutMs: 300000\n"
            )

        if self.enable_document_tools:
            inserts.append(
                "    - id: office-kit\n"
                "      name: '@deepseek-ai/dsh-office-kit'\n"
                "      config:\n"
                f"        outputDirectory: {office_out_json}\n"
                "    - id: skill-office\n"
                "      name: '@deepseek-ai/dsh-skill-office'\n"
                "      config:\n"
                "        pythonEnvironment: user\n"
                "    - id: tool-document\n"
                "      name: '@deepseek-ai/dsh-tool-document'\n"
                "      config:\n"
                "        maxImages: 20\n"
            )

        if inserts:
            blocks.append("- insert:\n" + "".join(inserts))

        return "\n".join(blocks)

    def _write_patch_file(self) -> Path:
        self._dsh_home.mkdir(parents=True, exist_ok=True)
        if self.enable_document_tools:
            (self._dsh_home / "office-kit" / "outputs").mkdir(parents=True, exist_ok=True)
        tmp_path = self._patch_path.with_suffix(".yml.tmp")
        tmp_path.write_text(self._render_patch_yaml(), encoding="utf-8")
        tmp_path.replace(self._patch_path)
        return self._patch_path

    def _build_cmd(self) -> list[str]:
        self._write_patch_file()
        return super()._build_cmd()

    def _build_env(self) -> dict[str, str]:
        self._write_patch_file()
        env = super()._build_env()
        env["DSH_HOME"] = str(self._dsh_home)
        env["STRATA_LOCAL_API_KEY"] = self.llama_api_key
        env["DSH_PERMISSION_MODE"] = (
            "danger-full-access" if self.yolo_mode else "workspace-write"
        )
        node_dir = _preferred_node_bin_dir()
        if node_dir:
            current_path = env.get("PATH", "")
            parts = [p for p in current_path.split(os.pathsep) if p]
            if node_dir not in parts:
                env["PATH"] = os.pathsep.join([node_dir, *parts])
        return env

    async def stop(self) -> None:
        try:
            await super().stop()
        finally:
            try:
                self._patch_path.unlink(missing_ok=True)
            except OSError:
                pass
