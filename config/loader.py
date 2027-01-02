#!/usr/bin/env python3
"""Zero-dependency centralized TOML configuration loader for server, gateway, and client.

Uses Python 3.11+ stdlib `tomllib` so it runs identically on desktop servers, Raspberry Pi
gateways, and CI/build hosts without installing third-party packages.

CLI usage:
  python3 config/loader.py --config agent-tunnel.toml --component gateway --format env
  python3 config/loader.py --config agent-tunnel.toml --component client --format json
  python3 config/loader.py --config agent-tunnel.toml --component server --format env
  python3 config/loader.py --config agent-tunnel.toml --get gateway.ssh_target
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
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


def _active_llm_profile(cfg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Return `(active_model_name, profile_dict)` for `[llm.models.<model>]` if configured."""
    llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    model_name = str(llm.get("model") or "").strip()
    models = llm.get("models")
    if isinstance(models, dict):
        if model_name and isinstance(models.get(model_name), dict):
            return model_name, dict(models[model_name])
        # Fallback: match by explicit alias field inside any profile
        for key, prof in models.items():
            if isinstance(prof, dict) and str(prof.get("alias") or "").strip() == model_name and model_name:
                return str(key), dict(prof)
    return model_name, {}


def _to_bool(val: Any, default: bool) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    s = str(val).strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"Invalid boolean value: {val!r}")


def _to_int(val: Any, name: str, default: int) -> int:
    if val is None or (isinstance(val, str) and not val.strip()):
        return default
    if isinstance(val, bool):
        raise ValueError(f"Invalid integer for {name}: {val!r}")
    try:
        return int(val)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid integer for {name}: {val!r}") from exc


def _to_argv_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, str):
        return shlex.split(val) if val.strip() else []
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val if str(x).strip()]
    raise ValueError(f"Invalid extra_args value (expected list or string): {val!r}")


def _resolve_repo_path(raw: str | Path | None, repo_root: Path) -> Path | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    p = Path(s).expanduser()
    if not p.is_absolute():
        p = repo_root / p
    return p.resolve()


def resolve_state_dir(
    cfg: dict[str, Any],
    *,
    repo_root: str | Path | None = None,
    ignore_env: bool = False,
) -> Path:
    """Resolve the centralized mutable state directory.

    Precedence:
      1. `AGENT_TUNNEL_HOME` env var (unless `ignore_env=True`)
      2. `[server].state_dir` in `agent-tunnel.toml` (supports `~` and repo-relative paths)
      3. `<repo_root>/.state` fallback (dev/tests)
    """
    root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
    if not ignore_env:
        env_home = os.environ.get("AGENT_TUNNEL_HOME", "").strip()
        if env_home:
            return Path(env_home).expanduser().resolve()
    srv = cfg.get("server") if isinstance(cfg.get("server"), dict) else {}
    raw_state = str(srv.get("state_dir") or "").strip()
    if raw_state:
        resolved = _resolve_repo_path(raw_state, root)
        if resolved is not None:
            return resolved
    return (root / ".state").resolve()


def _discover_fallback_gguf(models_dir: Path) -> Path | None:
    if not models_dir.is_dir():
        return None
    candidates: list[Path] = []
    for p in sorted(models_dir.rglob("*.gguf")):
        low = p.name.lower()
        if any(tok in low for tok in ("mmproj", "mtp", "dflash")):
            continue
        if "-of-" in low and "-00001-of-" not in low:
            continue
        candidates.append(p.resolve())
    return candidates[0] if candidates else None


def _read_strata_run_config(path: Path | None) -> dict[str, Any]:
    """Best-effort read of a Strata run config JSON (`strata-*.json`) to inspect model/companion paths."""
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _flag_value(argv: list[Any], *flags: str) -> str | None:
    items = [str(x) for x in argv]
    for i, tok in enumerate(items):
        if tok in flags and i + 1 < len(items) and not items[i + 1].startswith("--"):
            return items[i + 1]
    return None


def resolve_llama_launch_spec(
    cfg: dict[str, Any],
    *,
    repo_root: str | Path | None = None,
    profile_override: str | None = None,
) -> dict[str, Any]:
    """Resolve the complete local inference command line from `[llm]`, `[llm.local]`, and `[llm.models.*]`.

    Supports both `backend = "llama"` (default, `llama-server`) and `backend = "strata"` (`strata serve`).
    Swapping local GPU models only requires changing `[llm].model` in `agent-tunnel.toml`
    (or running `agent-tunnel llm use <profile>`).
    """
    root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
    llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    local = llm.get("local") if isinstance(llm.get("local"), dict) else {}
    models = llm.get("models") if isinstance(llm.get("models"), dict) else {}
    available_profiles = sorted(str(k) for k, v in models.items() if isinstance(v, dict))

    if profile_override is not None:
        target = profile_override.strip()
        if not target:
            raise ValueError("Empty profile override specified")
        if isinstance(models.get(target), dict):
            model_name, profile = target, dict(models[target])
        else:
            # Also allow matching by explicit alias
            matched: tuple[str, dict[str, Any]] | None = None
            for key, prof in models.items():
                if isinstance(prof, dict) and str(prof.get("alias") or "").strip() == target:
                    matched = (str(key), dict(prof))
                    break
            if matched is None:
                avail = ", ".join(available_profiles) or "(none)"
                raise ValueError(f"Unknown LLM profile {target!r}. Available profiles: {avail}")
            model_name, profile = matched
    else:
        model_name, profile = _active_llm_profile(cfg)
        if available_profiles and model_name and not profile:
            avail = ", ".join(available_profiles)
            raise ValueError(
                f"Configured [llm].model {model_name!r} does not match any [llm.models.*] profile. "
                f"Available profiles: {avail}"
            )

    merged: dict[str, Any] = dict(local)
    merged.update(profile)

    raw_backend = str(merged.get("backend") or "").strip().lower()
    if not raw_backend:
        raw_backend = "strata" if (merged.get("strata_config") or merged.get("strata_profile")) else "llama"
    if raw_backend not in ("llama", "strata"):
        raise ValueError(f"Unsupported local LLM backend {raw_backend!r} (expected 'llama' or 'strata')")

    host = str(merged.get("host") or "127.0.0.1").strip()
    port = _to_int(merged.get("port"), "port", 8090)

    if raw_backend == "strata":
        raw_bin = str(profile.get("bin") or (local.get("bin") if str(local.get("backend") or "").strip().lower() == "strata" else "") or "").strip()
        if not raw_bin:
            raw_bin = shutil.which("strata") or str(Path.home() / ".local" / "bin" / "strata")
        bin_path = _resolve_repo_path(raw_bin, root)
        if bin_path is None:
            raise ValueError("Unable to resolve strata binary path")

        strata_cfg_raw = merged.get("strata_config") or merged.get("strata_profile")
        strata_cfg_path = _resolve_repo_path(strata_cfg_raw, root)
        if strata_cfg_path is None:
            raise ValueError(f"Profile {model_name or '(active)'!r} uses backend='strata' but has no `strata_config` path")

        strata_doc = _read_strata_run_config(strata_cfg_path)
        strata_args = strata_doc.get("args") if isinstance(strata_doc.get("args"), list) else []

        gguf_raw = merged.get("gguf") or _flag_value(strata_args, "--model", "--native")
        gguf_path = _resolve_repo_path(gguf_raw, root) if gguf_raw else None
        mmproj_raw = merged.get("mmproj") or strata_doc.get("dsv41_mmproj") or _flag_value(strata_args, "--mmproj")
        mmproj_path = _resolve_repo_path(mmproj_raw, root) if mmproj_raw else None
        draft_raw = merged.get("model_draft") or strata_doc.get("dsv41_dspark") or _flag_value(strata_args, "--dspark-gguf", "--dspark")
        if isinstance(draft_raw, str) and draft_raw.lower() in ("on", "off", "auto", "none"):
            draft_raw = None
        draft_path = _resolve_repo_path(draft_raw, root) if draft_raw else None

        ctx_raw = profile.get("context_limit")
        if ctx_raw is None:
            ctx_from_cfg = _flag_value(strata_args, "--max-context", "--ctx")
            ctx_raw = ctx_from_cfg or llm.get("context_limit") or local.get("context_limit")
        ctx_size = _to_int(ctx_raw, "context_limit", 1048576)

        alias = str(merged.get("alias") or model_name or strata_doc.get("model_name") or "local-llm").strip()
        argv = [
            str(bin_path),
            "serve",
            "--profile",
            str(strata_cfg_path),
            "--host",
            host,
            "--port",
            str(port),
        ]
        if "parallel" in profile and profile["parallel"] is not None:
            argv += ["--parallel", str(_to_int(profile["parallel"], "parallel", 1))]
        if merged.get("shutdown_timeout") is not None:
            argv += ["--shutdown-timeout", str(_to_int(merged["shutdown_timeout"], "shutdown_timeout", 30))]
        if str(local.get("backend") or "").strip().lower() == "strata":
            argv.extend(_to_argv_list(local.get("extra_args")))
        argv.extend(_to_argv_list(profile.get("extra_args")))

        return {
            "backend": "strata",
            "model": model_name or alias,
            "alias": alias,
            "bin": str(bin_path),
            "strata_config": str(strata_cfg_path),
            "gguf": str(gguf_path) if gguf_path else None,
            "mmproj": str(mmproj_path) if mmproj_path else None,
            "model_draft": str(draft_path) if draft_path else None,
            "context_limit": ctx_size,
            "host": host,
            "port": port,
            "ld_library_path": "",
            "argv": argv,
            "profiles": available_profiles,
        }

    state_dir = resolve_state_dir(cfg, repo_root=root)
    raw_llama_bin = merged.get("bin")
    if not raw_llama_bin:
        bin_path = (state_dir / "bin" / "llama" / "llama-server").resolve()
    else:
        bin_path = _resolve_repo_path(raw_llama_bin, root)
        if (
            bin_path is not None
            and not bin_path.is_file()
            and str(raw_llama_bin).strip() == ".state/bin/llama/llama-server"
            and (state_dir / "bin" / "llama" / "llama-server").is_file()
        ):
            bin_path = (state_dir / "bin" / "llama" / "llama-server").resolve()
    if bin_path is None:
        raise ValueError("Unable to resolve llama-server binary path")

    gguf_path = _resolve_repo_path(merged.get("gguf"), root)
    if gguf_path is None and not available_profiles:
        gguf_path = _discover_fallback_gguf(state_dir / "models") or _discover_fallback_gguf(
            root / ".state" / "models"
        )

    alias = str(merged.get("alias") or model_name or (gguf_path.stem if gguf_path else "local-llm")).strip()
    ngl = merged.get("ngl", 99)
    parallel = _to_int(merged.get("parallel"), "parallel", 2)
    ctx_raw = merged.get("context_limit")
    if ctx_raw is None:
        ctx_raw = llm.get("context_limit")
    ctx_size = _to_int(ctx_raw, "context_limit", 1048576)
    kv_unified = _to_bool(merged.get("kv_unified"), True)
    cont_batching = _to_bool(merged.get("cont_batching"), True)
    raw_fa = merged.get("flash_attn", "on")
    if isinstance(raw_fa, bool):
        flash_attn = "on" if raw_fa else "off"
    else:
        flash_attn = str(raw_fa).strip() if raw_fa is not None else ""
    cache_type_k = str(merged["cache_type_k"]).strip() if "cache_type_k" in merged and merged["cache_type_k"] is not None else "q8_0"
    cache_type_v = str(merged["cache_type_v"]).strip() if "cache_type_v" in merged and merged["cache_type_v"] is not None else "q8_0"

    argv: list[str] = [str(bin_path)]
    if gguf_path is not None:
        argv += ["-m", str(gguf_path)]
    argv += ["--alias", alias, "--host", host, "--port", str(port)]
    if ngl is not None and str(ngl).strip() != "":
        argv += ["-ngl", str(ngl)]
    argv += ["--parallel", str(parallel), "--ctx-size", str(ctx_size)]
    if kv_unified:
        argv.append("--kv-unified")
    if cache_type_k:
        argv += ["--cache-type-k", cache_type_k]
    if cache_type_v:
        argv += ["--cache-type-v", cache_type_v]
    cache_type_k_swa = str(merged.get("cache_type_k_swa") or "").strip()
    cache_type_v_swa = str(merged.get("cache_type_v_swa") or "").strip()
    if cache_type_k_swa:
        argv += ["--cache-type-k-swa", cache_type_k_swa]
    if cache_type_v_swa:
        argv += ["--cache-type-v-swa", cache_type_v_swa]
    if cont_batching:
        argv.append("--cont-batching")
    if flash_attn:
        argv += ["--flash-attn", flash_attn]

    mmproj_path = _resolve_repo_path(merged.get("mmproj"), root)
    if mmproj_path is not None:
        argv += ["--mmproj", str(mmproj_path)]

    draft_path = _resolve_repo_path(merged.get("model_draft"), root)
    if draft_path is not None:
        argv += ["--model-draft", str(draft_path)]
        spec_type = str(merged.get("spec_type") or "").strip()
        if spec_type:
            argv += ["--spec-type", spec_type]
        if merged.get("spec_draft_n_max") is not None:
            argv += ["--spec-draft-n-max", str(_to_int(merged["spec_draft_n_max"], "spec_draft_n_max", 15))]
        if merged.get("ngl_draft") is not None:
            argv += ["-ngld", str(merged["ngl_draft"])]

    # Optional sampling & reasoning defaults
    for key, flag in (
        ("temp", "--temp"),
        ("top_p", "--top-p"),
        ("top_k", "--top-k"),
        ("min_p", "--min-p"),
        ("repeat_penalty", "--repeat-penalty"),
        ("reasoning_effort", "--reasoning-effort"),
        ("split_mode", "--split-mode"),
        ("tensor_split", "--tensor-split"),
    ):
        val = merged.get(key)
        if val is not None and str(val).strip() != "":
            argv += [flag, str(val)]

    # Append shared [llm.local].extra_args followed by per-profile extra_args
    argv.extend(_to_argv_list(local.get("extra_args")))
    argv.extend(_to_argv_list(profile.get("extra_args")))

    # Discover shared libraries (llama bin dir + any bundled cudart-* subdir)
    lib_dirs: list[str] = [str(bin_path.parent)]
    if bin_path.parent.is_dir():
        for child in sorted(bin_path.parent.iterdir()):
            if child.is_dir() and child.name.startswith("cudart"):
                lib_dirs.append(str(child))

    return {
        "backend": "llama",
        "model": model_name or alias,
        "alias": alias,
        "bin": str(bin_path),
        "strata_config": None,
        "gguf": str(gguf_path) if gguf_path else None,
        "mmproj": str(mmproj_path) if mmproj_path else None,
        "model_draft": str(draft_path) if draft_path else None,
        "context_limit": ctx_size,
        "host": host,
        "port": port,
        "ld_library_path": ":".join(lib_dirs),
        "argv": argv,
        "profiles": available_profiles,
    }


def _merged_gateway_section(cfg: dict[str, Any]) -> dict[str, Any]:
    """Return effective gateway/hook config dict (first-class `[gateway]` overrides `[hook]`)."""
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
    """Derive gateway base URL: explicit `gateway_url`, else strip `/wake` from `public_url` when enabled."""
    gw = str(hook.get("gateway_url") or "").strip()
    if gw:
        return gw.rstrip("/")
    if hook.get("gateway_enabled"):
        pub = str(hook.get("public_url") or "").strip().rstrip("/")
        if pub.endswith("/wake"):
            return pub[: -len("/wake")].rstrip("/")
        return pub
    return ""


# Backwards-compatible alias
_derive_gateway_base_url = derive_gateway_base_url


def resolve_server_settings(
    cfg: dict[str, Any], *, repo_root: str | Path | None = None
) -> dict[str, Any]:
    """Single canonical mapping from centralized `agent-tunnel.toml` to `Settings` field names."""
    root = Path(repo_root).resolve() if repo_root else Path(__file__).resolve().parent.parent
    net = cfg.get("network") or {}
    srv = cfg.get("server") or {}
    llm = cfg.get("llm") or {}
    pwr = srv.get("power") or {}
    hook = cfg.get("hook") or {}
    cli = cfg.get("client") or {}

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
    raw_state_dir = str(srv.get("state_dir") or "").strip()
    if raw_state_dir:
        resolved_state = _resolve_repo_path(raw_state_dir, root)
        if resolved_state is not None:
            out["home_dir"] = str(resolved_state)
    if "require_tailscale_header" in srv:
        out["require_tailscale_header"] = bool(srv["require_tailscale_header"])
    if "dev_local_bypass" in srv:
        out["dev_local_bypass"] = bool(srv["dev_local_bypass"])
    put("agy_bin", srv.get("agy_bin"))
    put("codex_bin", srv.get("codex_bin"))
    put("opencode_bin", srv.get("opencode_bin"))
    put("dsh_bin", srv.get("dsh_bin"))
    put("local_agent_provider", srv.get("local_agent_provider"))
    if isinstance(cfg.get("agents"), dict) and cfg["agents"]:
        out["custom_agents"] = cfg["agents"]
    put("ntfy_base_url", srv.get("ntfy_base_url"))
    put("ntfy_topic", srv.get("ntfy_topic"))
    if "registered_repos" in srv:
        out["registered_repos"] = _str_list(srv.get("registered_repos"))

    # Optional orthogonal external LLM endpoint ([llm] takes precedence over legacy [server].llama_server_url)
    if isinstance(llm, dict) and llm:
        if llm.get("enabled", True) and str(llm.get("base_url") or "").strip():
            _, llm_profile = _active_llm_profile(cfg)
            llm_local = llm.get("local") if isinstance(llm.get("local"), dict) else {}
            backend = str(
                llm_profile.get("backend")
                or llm.get("backend")
                or ("strata" if (llm_profile.get("strata_config") or llm_profile.get("strata_profile")) else llm_local.get("backend") or "")
            ).strip().lower()
            if backend:
                out["llm_backend"] = backend
            put(
                "local_agent_provider",
                llm_profile.get("local_provider")
                or llm.get("local_provider")
                or srv.get("local_agent_provider"),
            )
            put("llama_server_url", llm.get("base_url"))
            put("llama_api_key", llm.get("api_key"))
            put("llama_model_name", llm_profile.get("alias") or llm.get("model"))
            put("llama_context_limit", llm_profile.get("context_limit") or llm.get("context_limit"))
            if "slot_isolation" in llm_profile:
                out["llama_slot_isolation"] = bool(llm_profile["slot_isolation"])
            elif "slot_isolation" in llm:
                out["llama_slot_isolation"] = bool(llm["slot_isolation"])
            if "slot0_enabled" in llm_profile:
                out["llama_slot0_enabled"] = bool(llm_profile["slot0_enabled"])
            elif "slot0_enabled" in llm:
                out["llama_slot0_enabled"] = bool(llm["slot0_enabled"])
            if "slot0_visualize_enabled" in llm_profile:
                out["llama_slot0_visualize_enabled"] = bool(llm_profile["slot0_visualize_enabled"])
            elif "slot0_visualize_enabled" in llm:
                out["llama_slot0_visualize_enabled"] = bool(llm["slot0_visualize_enabled"])
            put(
                "llama_slot0_timeout_sec",
                llm_profile.get("slot0_timeout_sec")
                if "slot0_timeout_sec" in llm_profile
                else llm.get("slot0_timeout_sec"),
            )
            put(
                "llama_slot0_reasoning_effort",
                llm_profile.get("slot0_reasoning_effort") or llm.get("slot0_reasoning_effort"),
            )
            put("llama_worker_slot_id", llm.get("worker_slot_id"))
            put(
                "llama_worker_reasoning_effort",
                llm_profile.get("worker_reasoning_effort") or llm.get("worker_reasoning_effort"),
            )
            if "vision" in llm_profile:
                has_mmproj = _to_bool(llm_profile.get("vision"), False)
            elif "vision" in llm:
                has_mmproj = _to_bool(llm.get("vision"), False)
            else:
                mmproj_val = str(llm_profile.get("mmproj") or llm.get("mmproj") or "").strip()
                if not mmproj_val and backend == "strata":
                    strata_cfg_raw = llm_profile.get("strata_config") or llm_profile.get("strata_profile")
                    strata_cfg_path = _resolve_repo_path(strata_cfg_raw, root) if strata_cfg_raw else None
                    strata_doc = _read_strata_run_config(strata_cfg_path)
                    strata_args = strata_doc.get("args") if isinstance(strata_doc.get("args"), list) else []
                    mmproj_val = str(
                        strata_doc.get("dsv41_mmproj") or _flag_value(strata_args, "--mmproj") or ""
                    ).strip()
                has_mmproj = bool(mmproj_val)
            out["local_llm_vision"] = has_mmproj
        else:
            out["llama_server_url"] = ""
            out["llama_slot0_enabled"] = False
    elif srv.get("llama_server_url"):
        put("llama_server_url", srv.get("llama_server_url"))

    cors_origins = _str_list(srv.get("allowed_cors_origins"))
    client_pub = str(cli.get("public_url") or "").strip().rstrip("/")
    if client_pub:
        cors_origins.append(client_pub)
    if cors_origins:
        out["allowed_cors_origins"] = _dedupe(cors_origins)

    # Power management settings
    if "auto_sleep_enabled" in pwr:
        out["power_auto_sleep_enabled"] = bool(pwr["auto_sleep_enabled"])
    put("power_idle_timeout_sec", pwr.get("idle_timeout_sec"))
    put("power_wake_grace_sec", pwr.get("wake_grace_sec"))
    put("power_lock_grace_sec", pwr.get("lock_grace_sec"))
    put("power_approval_grace_sec", pwr.get("approval_grace_sec"))
    put("power_min_sleep_window_sec", pwr.get("min_sleep_window_sec"))
    put("power_rtc_lead_sec", pwr.get("rtc_lead_sec"))
    put("power_vram_tmpfs_path", pwr.get("vram_tmpfs_path"))
    put("power_vram_ram_headroom_gib", pwr.get("vram_ram_headroom_gib"))
    if "strata_unload_on_sleep" in pwr:
        out["power_strata_unload_on_sleep"] = bool(pwr["strata_unload_on_sleep"])
    if "strata_reload_on_wake" in pwr:
        out["power_strata_reload_on_wake"] = bool(pwr["strata_reload_on_wake"])
    put("power_strata_unload_wait_sec", pwr.get("strata_unload_wait_sec"))
    if "check_local_activity" in pwr:
        out["power_check_local_activity"] = bool(pwr["check_local_activity"])

    gw_sec = _merged_gateway_section(cfg)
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

    stg = cfg.get("storage") if isinstance(cfg.get("storage"), dict) else {}
    if stg:
        stg_enabled = _to_bool(stg.get("enabled"), False)
        stg_pub = str(stg.get("public_url") or "").strip().rstrip("/")
        stg_lan = str(stg.get("lan_url") or "").strip().rstrip("/")
        stg_secret = str(stg.get("secret") or "").strip()
        if stg_enabled and (stg_pub or stg_lan):
            out["storage_enabled"] = True
            if stg_pub:
                out["storage_public_url"] = stg_pub
            if stg_lan:
                out["storage_lan_url"] = stg_lan
            if stg_secret:
                out["storage_secret"] = stg_secret
            put("storage_presign_ttl_sec", stg.get("presign_ttl_sec"))
            put("storage_max_upload_mb", stg.get("max_upload_mb"))

    return out


def resolve_server_env(cfg: dict[str, Any]) -> dict[str, str]:
    """Flatten centralized config into `AGENT_TUNNEL_*` environment values for `server/`."""
    env: dict[str, str] = {}
    for field_name, val in resolve_server_settings(cfg).items():
        key = f"AGENT_TUNNEL_{field_name.upper()}"
        if isinstance(val, bool):
            env[key] = "true" if val else "false"
        elif isinstance(val, (list, dict)):
            env[key] = json.dumps(val)
        elif val == "":
            env[key] = ""
        else:
            s = str(val).strip()
            if s != "":
                env[key] = s
    return env


def resolve_gateway_env(cfg: dict[str, Any]) -> dict[str, str]:
    """Flatten centralized config into `GATEWAY_*` (and compat `WAKE_*`) env values for `gateway/`."""
    net = cfg.get("network") or {}
    srv = cfg.get("server") or {}
    gw_sec = _merged_gateway_section(cfg)
    cli = cfg.get("client") or {}

    origins = _str_list(gw_sec.get("allowed_origins"))
    srv_pub = str(srv.get("public_url") or "").strip().rstrip("/")
    cli_pub = str(cli.get("public_url") or "").strip().rstrip("/")
    if srv_pub:
        origins.append(srv_pub)
    if cli_pub:
        origins.append(cli_pub)
    origins = _dedupe(origins)

    broadcasts = _str_list(gw_sec.get("broadcast_addrs")) or ["255.255.255.255"]
    login = str(net.get("tailnet_login") or "").strip()
    token = str(gw_sec.get("token") or gw_sec.get("wake_token") or "")

    def _bool_str(val: Any) -> str:
        try:
            return "true" if _to_bool(val, False) else "false"
        except ValueError:
            return "true" if bool(val) else "false"

    gw_public = derive_gateway_base_url(gw_sec)
    ts_port = gw_sec.get("tailscale_port")
    if not ts_port and gw_public:
        from urllib.parse import urlparse

        try:
            ts_port = urlparse(gw_public).port
        except ValueError:
            ts_port = None
    ts_port = ts_port or 443
    stg = cfg.get("storage") if isinstance(cfg.get("storage"), dict) else {}
    stg_enabled = _to_bool(stg.get("enabled"), False)
    stg_pub = str(stg.get("public_url") or "").strip().rstrip("/") if stg_enabled else ""
    stg_lan = str(stg.get("lan_url") or "").strip().rstrip("/") if stg_enabled else ""
    stg_secret = str(stg.get("secret") or "").strip() if stg_enabled else ""
    stg_ttl = str(stg.get("presign_ttl_sec") or 3600)
    stg_max_mb = str(stg.get("max_upload_mb") or 500)

    return {
        "WAKE_BIND_HOST": str(gw_sec.get("bind_host") or "127.0.0.1"),
        "WAKE_BIND_PORT": str(gw_sec.get("bind_port") or 8787),
        "WAKE_TAILSCALE_PORT": str(ts_port),
        "WAKE_TAILSCALE_PATH": str(gw_sec.get("tailscale_path") or "/wake"),
        "WAKE_SSH_TARGET": str(gw_sec.get("ssh_target") or ""),
        "WAKE_DESKTOP_MACS": ",".join(_str_list(srv.get("macs"))),
        "WAKE_BROADCAST_ADDRS": ",".join(broadcasts),
        "WAKE_DESKTOP_IP": str(srv.get("lan_ip") or ""),
        "WAKE_ALLOWED_ORIGINS": ",".join(origins),
        "WAKE_ALLOWED_LOGINS": login,
        "WAKE_REQUIRE_TAILSCALE_HEADER": "true",
        "WAKE_TOKEN": token,
        "GATEWAY_ENABLED": _bool_str(gw_sec.get("gateway_enabled", False)),
        "GATEWAY_RUNTIME": str(gw_sec.get("runtime") or "python").strip().lower(),
        "GATEWAY_WAKE_ON_APP_OPEN": _bool_str(gw_sec.get("wake_on_app_open", False)),
        "GATEWAY_UPSTREAM_URL": str(gw_sec.get("upstream_url") or srv.get("public_url") or "").strip().rstrip("/"),
        "GATEWAY_PUBLIC_URL": gw_public,
        "GATEWAY_TOKEN": token,
        "GATEWAY_NTFY_BASE_URL": str(gw_sec.get("ntfy_base_url") or "").strip(),
        "GATEWAY_STORAGE_PUBLIC_URL": stg_pub,
        "GATEWAY_STORAGE_LAN_URL": stg_lan,
        "GATEWAY_STORAGE_SECRET": stg_secret,
        "GATEWAY_STORAGE_PRESIGN_TTL_SEC": stg_ttl,
        "GATEWAY_STORAGE_MAX_UPLOAD_MB": stg_max_mb,
    }


def resolve_storage_env(cfg: dict[str, Any]) -> dict[str, str]:
    """Flatten centralized config into `STORAGE_*` environment values for `storage/`."""
    net = cfg.get("network") or {}
    srv = cfg.get("server") or {}
    gw_sec = _merged_gateway_section(cfg)
    cli = cfg.get("client") or {}
    stg = cfg.get("storage") if isinstance(cfg.get("storage"), dict) else {}

    origins = _str_list(stg.get("allowed_origins"))
    for raw_url in (
        derive_gateway_base_url(gw_sec),
        str(srv.get("public_url") or "").strip().rstrip("/"),
        str(cli.get("public_url") or "").strip().rstrip("/"),
    ):
        if raw_url:
            origins.append(raw_url)
    origins = _dedupe(origins)

    pub_url = str(stg.get("public_url") or "").strip().rstrip("/")
    ts_port = stg.get("tailscale_port")
    if not ts_port and pub_url:
        from urllib.parse import urlparse

        try:
            ts_port = urlparse(pub_url).port
        except ValueError:
            ts_port = None
    ts_port = ts_port or 8443

    return {
        "STORAGE_ENABLED": "true" if _to_bool(stg.get("enabled"), False) else "false",
        "STORAGE_SSH_TARGET": str(stg.get("ssh_target") or "").strip(),
        "STORAGE_BIND_HOST": str(stg.get("bind_host") or "127.0.0.1"),
        "STORAGE_BIND_PORT": str(stg.get("bind_port") or 8788),
        "STORAGE_TAILSCALE_PORT": str(ts_port),
        "STORAGE_PUBLIC_URL": pub_url,
        "STORAGE_LAN_URL": str(stg.get("lan_url") or "").strip().rstrip("/"),
        "STORAGE_DATA_DIR": str(stg.get("data_dir") or "~/.local/state/agent-tunnel-storage"),
        "STORAGE_SECRET": str(stg.get("secret") or "").strip(),
        "STORAGE_ALLOWED_ORIGINS": ",".join(origins),
        "STORAGE_ALLOWED_LOGINS": str(net.get("tailnet_login") or "").strip(),
        "STORAGE_REQUIRE_TAILSCALE_HEADER": "false",
        "STORAGE_PRESIGN_TTL_SEC": str(stg.get("presign_ttl_sec") or 3600),
        "STORAGE_MAX_UPLOAD_MB": str(stg.get("max_upload_mb") or 500),
        "STORAGE_MAX_DISK_GB": str(stg.get("max_disk_gb") or 100),
        "STORAGE_ORPHAN_UPLOAD_TTL_HOURS": str(stg.get("orphan_upload_ttl_hours") or 24),
    }


# Backwards-compatible alias for legacy callers/tests
resolve_hook_env = resolve_gateway_env


def resolve_client_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Build runtime JSON config for `client/` (supports gateway, same-origin, and standalone deploys)."""
    hook = cfg.get("hook") or {}
    gw_sec = _merged_gateway_section(cfg)
    cli = cfg.get("client") or {}
    server_url = str(cli.get("server_url") or "").strip().rstrip("/")
    gw_base = derive_gateway_base_url(gw_sec)
    default_wake = (
        str(hook.get("public_url") or "").strip()
        or (f"{gw_base}/wake" if gw_base else "")
    ) if gw_sec.get("enabled", True) else ""
    wake_url = str(cli.get("wake_url") or default_wake or "").strip()
    gateway_enabled = bool(gw_sec.get("gateway_enabled", False))
    # Never expose master GATEWAY_TOKEN in client runtime-config.json when gateway mode is active;
    # gateway clients authenticate via Tailscale-User-Login and wake via /api/v1/gateway/wake.
    wake_token = (
        None
        if gateway_enabled
        else (str(gw_sec.get("token") or gw_sec.get("wake_token") or "").strip() or None)
    )
    stg = cfg.get("storage") if isinstance(cfg.get("storage"), dict) else {}
    stg_enabled = _to_bool(stg.get("enabled"), False) and bool(
        str(stg.get("public_url") or stg.get("lan_url") or "").strip()
    )
    return {
        "server_url": server_url,
        "wake_url": wake_url or None,
        "wake_token": wake_token,
        "public_url": str(cli.get("public_url") or "").strip().rstrip("/") or None,
        "deploy_target": str(cli.get("deploy_target") or "").strip() or None,
        "gateway_enabled": gateway_enabled,
        "wake_on_app_open": bool(gw_sec.get("wake_on_app_open", False)),
        "storage_enabled": stg_enabled,
        "storage_max_upload_mb": int(stg.get("max_upload_mb") or 500) if stg_enabled else 500,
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
    parser.add_argument(
        "--component",
        choices=("server", "gateway", "hook", "storage", "client", "llama"),
        default=None,
    )
    parser.add_argument("--format", choices=("env", "shell", "json", "cmd"), default="json")
    parser.add_argument("--profile", default=None, help="Optional [llm.models.<profile>] override for --component llama")
    parser.add_argument("--get", default=None, help="Dotted key lookup (e.g. gateway.ssh_target)")
    parser.add_argument(
        "--state-dir",
        action="store_true",
        help="Print resolved state dir (AGENT_TUNNEL_HOME > [server].state_dir > <repo>/.state)",
    )
    args = parser.parse_args(argv)

    cfg = load_central_config(args.config)
    if args.state_dir:
        cfg_path = discover_config_path(args.config)
        repo_root = cfg_path.parent if cfg_path else Path(__file__).resolve().parent.parent
        print(resolve_state_dir(cfg, repo_root=repo_root))
        return 0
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
    elif args.component in ("gateway", "hook"):
        data = resolve_gateway_env(cfg)
    elif args.component == "storage":
        data = resolve_storage_env(cfg)
    elif args.component == "client":
        data = resolve_client_config(cfg)
    elif args.component == "llama":
        cfg_path = discover_config_path(args.config)
        repo_root = cfg_path.parent if cfg_path else Path(__file__).resolve().parent.parent
        data = resolve_llama_launch_spec(cfg, repo_root=repo_root, profile_override=args.profile)
    else:
        data = cfg

    if args.format == "cmd" and args.component == "llama":
        print(" ".join(shlex.quote(x) for x in data["argv"]))
    elif args.format == "json":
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
