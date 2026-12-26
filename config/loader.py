#!/usr/bin/env python3
"""Zero-dependency centralized TOML configuration loader for server, hook, and client.

Uses Python 3.11+ stdlib `tomllib` so it runs identically on desktop servers, Raspberry Pi
hooks, and CI/build hosts without installing third-party packages.

CLI usage:
  python3 config/loader.py --config agent-tunnel.toml --component hook --format env
  python3 config/loader.py --config agent-tunnel.toml --component client --format json
  python3 config/loader.py --config agent-tunnel.toml --component server --format env
  python3 config/loader.py --config agent-tunnel.toml --get hook.ssh_target
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import sys
import tomllib
from typing import Any


def discover_config_path(explicit: str | Path | None = None, *, start_dir: Path | None = None) -> Path | None:
    """Locate `agent-tunnel.toml` from explicit arg, AGENT_TUNNEL_CONFIG, or parent directories."""
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    env_path = os.environ.get("AGENT_TUNNEL_CONFIG", "").strip()
    if env_path:
        candidates.append(Path(env_path).expanduser())
    base = (start_dir or Path(__file__).resolve().parent.parent).resolve()
    candidates.append(base / "agent-tunnel.toml")
    candidates.append(base.parent / "agent-tunnel.toml")
    for p in candidates:
        if p.is_file():
            return p.resolve()
    return None


def load_central_config(path: str | Path | None = None, *, start_dir: Path | None = None) -> dict[str, Any]:
    """Load and return raw dict from `agent-tunnel.toml` (empty dict if absent)."""
    found = discover_config_path(path, start_dir=start_dir)
    if not found:
        return {}
    with found.open("rb") as f:
        data = tomllib.load(f)
    return data if isinstance(data, dict) else {}


def _str_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str) and val.strip():
        return [x.strip() for x in val.split(",") if x.strip()]
    return []


def _dedupe(items: list[str]) -> list[str]:
    out: list[str] = []
    for item in items:
        if item and item not in out:
            out.append(item)
    return out


def resolve_server_env(cfg: dict[str, Any]) -> dict[str, str]:
    """Flatten centralized config into `AGENT_TUNNEL_*` environment values for `server/`."""
    net = cfg.get("network") or {}
    srv = cfg.get("server") or {}
    llm = cfg.get("llm") or {}
    pwr = srv.get("power") or {}
    hook = cfg.get("hook") or {}
    cli = cfg.get("client") or {}

    env: dict[str, str] = {}

    def put(key: str, val: Any) -> None:
        if val is None:
            return
        if isinstance(val, bool):
            env[key] = "true" if val else "false"
        elif isinstance(val, (list, dict)):
            env[key] = json.dumps(val)
        else:
            s = str(val).strip()
            if s != "":
                env[key] = s

    login = str(net.get("tailnet_login") or "").strip()
    if login:
        put("AGENT_TUNNEL_ALLOWED_TAILSCALE_LOGINS", [login])

    put("AGENT_TUNNEL_BIND_HOST", srv.get("bind_host"))
    put("AGENT_TUNNEL_BIND_PORT", srv.get("bind_port"))
    put("AGENT_TUNNEL_PUBLIC_BASE_URL", srv.get("public_url"))
    put("AGENT_TUNNEL_REQUIRE_TAILSCALE_HEADER", srv.get("require_tailscale_header"))
    put("AGENT_TUNNEL_DEV_LOCAL_BYPASS", srv.get("dev_local_bypass"))
    put("AGENT_TUNNEL_AGY_BIN", srv.get("agy_bin"))
    put("AGENT_TUNNEL_CODEX_BIN", srv.get("codex_bin"))
    put("AGENT_TUNNEL_OPENCODE_BIN", srv.get("opencode_bin"))
    if isinstance(cfg.get("agents"), dict) and cfg["agents"]:
        put("AGENT_TUNNEL_CUSTOM_AGENTS", cfg["agents"])
    put("AGENT_TUNNEL_NTFY_BASE_URL", srv.get("ntfy_base_url"))
    put("AGENT_TUNNEL_NTFY_TOPIC", srv.get("ntfy_topic"))
    if "registered_repos" in srv:
        put("AGENT_TUNNEL_REGISTERED_REPOS", _str_list(srv.get("registered_repos")))

    # Optional orthogonal external LLM endpoint ([llm] takes precedence over legacy [server].llama_server_url)
    if llm:
        if llm.get("enabled", True) and str(llm.get("base_url") or "").strip():
            put("AGENT_TUNNEL_LLAMA_SERVER_URL", llm.get("base_url"))
            put("AGENT_TUNNEL_LLAMA_API_KEY", llm.get("api_key"))
            put("AGENT_TUNNEL_LLAMA_MODEL_NAME", llm.get("model"))
            put("AGENT_TUNNEL_LLAMA_CONTEXT_LIMIT", llm.get("context_limit"))
            put("AGENT_TUNNEL_LLAMA_SLOT_ISOLATION", llm.get("slot_isolation"))
            put("AGENT_TUNNEL_LLAMA_SLOT0_ENABLED", llm.get("slot0_enabled"))
            put("AGENT_TUNNEL_LLAMA_WORKER_SLOT_ID", llm.get("worker_slot_id"))
        else:
            env["AGENT_TUNNEL_LLAMA_SERVER_URL"] = ""
            env["AGENT_TUNNEL_LLAMA_SLOT0_ENABLED"] = "false"
    elif srv.get("llama_server_url"):
        put("AGENT_TUNNEL_LLAMA_SERVER_URL", srv.get("llama_server_url"))

    cors_origins = _str_list(srv.get("allowed_cors_origins"))
    client_pub = str(cli.get("public_url") or "").strip().rstrip("/")
    if client_pub:
        cors_origins.append(client_pub)
    if cors_origins:
        put("AGENT_TUNNEL_ALLOWED_CORS_ORIGINS", _dedupe(cors_origins))

    # Power management settings
    put("AGENT_TUNNEL_POWER_AUTO_SLEEP_ENABLED", pwr.get("auto_sleep_enabled"))
    put("AGENT_TUNNEL_POWER_IDLE_TIMEOUT_SEC", pwr.get("idle_timeout_sec"))
    put("AGENT_TUNNEL_POWER_WAKE_GRACE_SEC", pwr.get("wake_grace_sec"))
    put("AGENT_TUNNEL_POWER_APPROVAL_GRACE_SEC", pwr.get("approval_grace_sec"))
    put("AGENT_TUNNEL_POWER_MIN_SLEEP_WINDOW_SEC", pwr.get("min_sleep_window_sec"))
    put("AGENT_TUNNEL_POWER_RTC_LEAD_SEC", pwr.get("rtc_lead_sec"))
    put("AGENT_TUNNEL_POWER_VRAM_TMPFS_PATH", pwr.get("vram_tmpfs_path"))
    put("AGENT_TUNNEL_POWER_VRAM_RAM_HEADROOM_GIB", pwr.get("vram_ram_headroom_gib"))
    put("AGENT_TUNNEL_POWER_CHECK_LOCAL_ACTIVITY", pwr.get("check_local_activity"))

    if hook.get("enabled", True):
        put("AGENT_TUNNEL_WAKE_SERVICE_URL", hook.get("public_url"))
        put("AGENT_TUNNEL_WAKE_SERVICE_TOKEN", hook.get("wake_token"))

    return env


def resolve_hook_env(cfg: dict[str, Any]) -> dict[str, str]:
    """Flatten centralized config into `WAKE_*` environment values for `hook/`."""
    net = cfg.get("network") or {}
    srv = cfg.get("server") or {}
    hook = cfg.get("hook") or {}
    cli = cfg.get("client") or {}

    origins = _str_list(hook.get("allowed_origins"))
    srv_pub = str(srv.get("public_url") or "").strip().rstrip("/")
    cli_pub = str(cli.get("public_url") or "").strip().rstrip("/")
    if srv_pub:
        origins.append(srv_pub)
    if cli_pub:
        origins.append(cli_pub)
    origins = _dedupe(origins)

    broadcasts = _str_list(hook.get("broadcast_addrs")) or ["255.255.255.255"]
    login = str(net.get("tailnet_login") or "").strip()

    return {
        "WAKE_BIND_HOST": str(hook.get("bind_host") or "127.0.0.1"),
        "WAKE_BIND_PORT": str(hook.get("bind_port") or 8787),
        "WAKE_TAILSCALE_PATH": str(hook.get("tailscale_path") or "/wake"),
        "WAKE_SSH_TARGET": str(hook.get("ssh_target") or ""),
        "WAKE_DESKTOP_MACS": ",".join(_str_list(srv.get("macs"))),
        "WAKE_BROADCAST_ADDRS": ",".join(broadcasts),
        "WAKE_DESKTOP_IP": str(srv.get("lan_ip") or ""),
        "WAKE_ALLOWED_ORIGINS": ",".join(origins),
        "WAKE_ALLOWED_LOGINS": login,
        "WAKE_REQUIRE_TAILSCALE_HEADER": "true",
        "WAKE_TOKEN": str(hook.get("wake_token") or ""),
    }


def resolve_client_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Build runtime JSON config for `client/` (supports both same-origin and standalone deploys)."""
    hook = cfg.get("hook") or {}
    cli = cfg.get("client") or {}
    server_url = str(cli.get("server_url") or "").strip().rstrip("/")
    wake_url = str(cli.get("wake_url") or (hook.get("public_url") if hook.get("enabled", True) else "") or "").strip()
    wake_token = str(hook.get("wake_token") or "").strip() or None
    return {
        "server_url": server_url,
        "wake_url": wake_url or None,
        "wake_token": wake_token,
        "public_url": str(cli.get("public_url") or "").strip().rstrip("/") or None,
        "deploy_target": str(cli.get("deploy_target") or "").strip() or None,
    }


def _dig(cfg: dict[str, Any], dotted: str) -> Any:
    cur: Any = cfg
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Centralized agent-tunnel TOML config loader")
    parser.add_argument("--config", default=None, help="Path to agent-tunnel.toml")
    parser.add_argument("--component", choices=("server", "hook", "client"), default=None)
    parser.add_argument("--format", choices=("env", "shell", "json"), default="json")
    parser.add_argument("--get", default=None, help="Dotted key lookup (e.g. hook.ssh_target)")
    args = parser.parse_args(argv)

    cfg = load_central_config(args.config)
    if args.get:
        val = _dig(cfg, args.get)
        if val is None:
            return 0
        if isinstance(val, list):
            print(",".join(str(x) for x in val))
        elif isinstance(val, bool):
            print("true" if val else "false")
        else:
            print(val)
        return 0

    if args.component == "server":
        data: dict[str, Any] = resolve_server_env(cfg)
    elif args.component == "hook":
        data = resolve_hook_env(cfg)
    elif args.component == "client":
        data = resolve_client_config(cfg)
    else:
        data = cfg

    if args.format == "json":
        print(json.dumps(data, indent=2))
    elif args.format == "env":
        for k, v in data.items():
            if v is not None:
                print(f"{k}={v}")
    elif args.format == "shell":
        for k, v in data.items():
            if v is not None:
                print(f"{k}={shlex.quote(str(v))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
