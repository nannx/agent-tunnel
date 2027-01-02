#!/usr/bin/env python3
"""Config-driven launcher for local `llama-server` managed by agent-tunnel.

Reads `[llm]`, `[llm.local]`, and `[llm.models.<active>]` from `agent-tunnel.toml`,
sets `LD_LIBRARY_PATH` (including bundled `cudart-*` libraries), and `execv`s directly
into `llama-server` so systemd tracks the real server PID with zero wrapper overhead.

Swapping local GPU models requires only changing `[llm].model` in `agent-tunnel.toml`
(or running `agent-tunnel llm use <profile>`) and restarting `agent-tunnel-llm.service`.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shlex
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config.loader import discover_config_path, load_central_config, resolve_llama_launch_spec  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Launch local llama-server from agent-tunnel.toml")
    parser.add_argument("--config", default=None, help="Path to agent-tunnel.toml")
    parser.add_argument("--profile", default=None, help="Override active [llm.models.<profile>]")
    parser.add_argument("--dry-run", action="store_true", help="Print resolved command and exit")
    args = parser.parse_args(argv)

    if args.config:
        explicit = Path(args.config).expanduser()
        if not explicit.is_file():
            print(f"[llama-launcher] ERROR: config file not found: {args.config}", file=sys.stderr)
            return 1
        cfg_path: Path | None = explicit.resolve()
    else:
        cfg_path = discover_config_path(None, start_dir=REPO_ROOT)
    cfg = load_central_config(cfg_path, start_dir=REPO_ROOT) if cfg_path else {}
    repo_root = cfg_path.parent if cfg_path else REPO_ROOT

    try:
        spec = resolve_llama_launch_spec(cfg, repo_root=repo_root, profile_override=args.profile)
    except ValueError as exc:
        print(f"[llama-launcher] ERROR: {exc}", file=sys.stderr)
        return 1

    backend = spec.get("backend", "llama")
    if args.dry_run:
        if spec.get("ld_library_path"):
            print(f"LD_LIBRARY_PATH={shlex.quote(spec['ld_library_path'])}")
        print(" ".join(shlex.quote(x) for x in spec["argv"]))
        return 0

    bin_path = Path(spec["bin"])
    if not bin_path.is_file():
        print(f"[llm-launcher] ERROR: {backend} binary not found: {bin_path}", file=sys.stderr)
        return 1
    if not os.access(bin_path, os.X_OK):
        print(f"[llm-launcher] ERROR: {backend} binary is not executable: {bin_path}", file=sys.stderr)
        return 1
    if backend == "strata":
        strata_cfg = spec.get("strata_config")
        if not strata_cfg or not Path(strata_cfg).is_file():
            print(f"[llm-launcher] ERROR: strata config not found for '{spec['model']}': {strata_cfg}", file=sys.stderr)
            return 1
        if spec.get("gguf") and not Path(spec["gguf"]).is_file():
            print(f"[llm-launcher] ERROR: model GGUF not found for '{spec['model']}': {spec['gguf']}", file=sys.stderr)
            return 1
    else:
        if not spec.get("gguf") or not Path(spec["gguf"]).is_file():
            print(f"[llm-launcher] ERROR: model GGUF not found for '{spec['model']}': {spec.get('gguf')}", file=sys.stderr)
            return 1
    for opt_key in ("mmproj", "model_draft"):
        val = spec.get(opt_key)
        if val and not Path(val).is_file():
            print(f"[llm-launcher] ERROR: configured {opt_key} not found: {val}", file=sys.stderr)
            return 1

    if spec.get("ld_library_path"):
        existing_ld = os.environ.get("LD_LIBRARY_PATH", "").strip()
        os.environ["LD_LIBRARY_PATH"] = (
            f"{spec['ld_library_path']}:{existing_ld}" if existing_ld else spec["ld_library_path"]
        )
    detail = f"strata_config={spec['strata_config']}" if backend == "strata" else f"gguf={spec['gguf']}"
    print(
        f"[llm-launcher] Starting backend='{backend}' profile='{spec['model']}' alias='{spec['alias']}' "
        f"ctx={spec['context_limit']} {detail}",
        file=sys.stderr,
        flush=True,
    )
    try:
        os.execv(str(bin_path), spec["argv"])
    except OSError as exc:
        print(f"[llm-launcher] ERROR: failed to exec {bin_path}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
