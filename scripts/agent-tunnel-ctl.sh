#!/usr/bin/env bash
set -Eeuo pipefail

# Centralized, transactional installer, uninstaller, and controller for agent-tunnel.
# All mutable state lives strictly inside <REPO_ROOT>/.state/.
# Every external integration (systemd unit symlink, CLI shim symlink, tailscale serve)
# is recorded in <REPO_ROOT>/.state/install-manifest.json and rolled back atomically
# on install error or removed cleanly on uninstall.

SCRIPT_PATH="$(readlink -f "${BASH_SOURCE[0]}")"
REPO_ROOT="$(cd "$(dirname "$SCRIPT_PATH")/.." && pwd)"
CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
if [[ -n "${AGENT_TUNNEL_HOME:-}" ]]; then
  STATE_DIR="${AGENT_TUNNEL_HOME/#\~/$HOME}"
elif [[ -f "$CONFIG_FILE" && -f "$REPO_ROOT/config/loader.py" ]]; then
  STATE_DIR="$(python3 "$REPO_ROOT/config/loader.py" --config "$CONFIG_FILE" --state-dir 2>/dev/null || echo "$REPO_ROOT/.state")"
else
  STATE_DIR="$REPO_ROOT/.state"
fi
STATE_DIR="${STATE_DIR:-$REPO_ROOT/.state}"
MANIFEST_PATH="$STATE_DIR/install-manifest.json"
UNIT_NAME="agent-tunnel.service"
NTFY_UNIT_NAME="agent-tunnel-ntfy.service"
LLM_UNIT_NAME="agent-tunnel-llm.service"
LEGACY_LLAMA_UNIT_NAME="agent-tunnel-llama.service"

DEFAULT_SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
DEFAULT_BIN_DIR="$HOME/.local/bin"

log()  { printf '[agent-tunnel] %s\n' "$*"; }
warn() { printf '[agent-tunnel] WARN: %s\n' "$*" >&2; }
err()  { printf '[agent-tunnel] ERROR: %s\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# Transactional Rollback Stack (LIFO) for Atomic Installation
# ---------------------------------------------------------------------------
ROLLBACK_STACK=()
INSTALL_IN_PROGRESS=0
STAGING_DIR=""

push_rollback() {
  ROLLBACK_STACK+=("$1")
}

run_rollback() {
  local exit_code=$?
  if [[ "$INSTALL_IN_PROGRESS" -eq 0 ]]; then
    return
  fi
  INSTALL_IN_PROGRESS=0
  err "Installation failed (exit $exit_code) — rolling back all changes atomically..."
  local i
  for (( i=${#ROLLBACK_STACK[@]}-1; i>=0; i-- )); do
    eval "${ROLLBACK_STACK[$i]}" || true
  done
  if [[ -n "$STAGING_DIR" && -d "$STAGING_DIR" ]]; then
    rm -rf "$STAGING_DIR" || true
  fi
  err "Rollback complete. Host system restored cleanly."
  exit "$exit_code"
}

canon_path() {
  readlink -m "$1" 2>/dev/null || printf '%s' "$1"
}

should_use_systemctl() {
  local systemd_dir="$1"
  local no_systemctl="$2"
  [[ "$no_systemctl" -eq 0 ]] || return 1
  [[ "${AGENT_TUNNEL_SKIP_SYSTEMCTL:-0}" != "1" ]] || return 1
  command -v systemctl >/dev/null 2>&1 || return 1
  # Never touch the host's live `systemctl --user` daemon when targeting a custom/isolated --systemd-dir
  [[ "$(canon_path "$systemd_dir")" == "$(canon_path "$DEFAULT_SYSTEMD_DIR")" ]] || return 1
  return 0
}

unit_belongs_to_state() {
  local systemd_dir="$1"
  local unit_name="$2"
  local link_path="$systemd_dir/$unit_name"
  local canon_state
  canon_state="$(canon_path "$STATE_DIR")"
  if [[ -L "$link_path" ]]; then
    local target
    target="$(canon_path "$link_path")"
    [[ "$target" == "$canon_state"/* ]] && return 0
    return 1
  fi
  # If symlink is absent, only control the unit when operating on the repo's default .state directory
  [[ "$canon_state" == "$(canon_path "$REPO_ROOT/.state")" ]]
}

safe_unlink_owned_symlink() {
  local link_path="$1"
  if [[ -L "$link_path" ]]; then
    local target canon_state canon_default_state
    target="$(readlink -f "$link_path" 2>/dev/null || readlink "$link_path" 2>/dev/null || true)"
    canon_state="$(canon_path "$STATE_DIR")"
    canon_default_state="$(canon_path "$REPO_ROOT/.state")"
    case "$target" in
      "$canon_state"/*|"$STATE_DIR"/*|"$REPO_ROOT/scripts/agent-tunnel-ctl.sh")
        rm -f "$link_path"
        log "Removed symlink: $link_path"
        ;;
      "$REPO_ROOT"/*)
        if [[ "$canon_state" == "$canon_default_state" ]]; then
          rm -f "$link_path"
          log "Removed symlink: $link_path"
        else
          warn "Skipped $link_path (belongs to different state dir -> $target)"
        fi
        ;;
      *)
        warn "Skipped $link_path (points outside $REPO_ROOT -> $target)"
        ;;
    esac
  fi
}

atomic_symlink() {
  local target="$1"
  local link_path="$2"
  mkdir -p "$(dirname "$link_path")"
  local tmp_link="${link_path}.tmp.$$"
  ln -sfn "$target" "$tmp_link"
  mv -Tf "$tmp_link" "$link_path"
}

# ---------------------------------------------------------------------------
# INSTALL (Atomic All-or-Nothing)
# ---------------------------------------------------------------------------
cmd_install() {
  local systemd_dir="$DEFAULT_SYSTEMD_DIR"
  local bin_dir="$DEFAULT_BIN_DIR"
  local skip_deps=0
  local skip_client=0
  local skip_systemd=0
  local skip_bin=0
  local no_systemctl=0
  local enable_service=0
  local enable_tailscale=0
  local with_local_llama=0
  local bind_port="${AGENT_TUNNEL_BIND_PORT:-8443}"

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --systemd-dir) systemd_dir="$2"; shift 2 ;;
      --bin-dir) bin_dir="$2"; shift 2 ;;
      --port) bind_port="$2"; shift 2 ;;
      --skip-deps) skip_deps=1; shift ;;
      --skip-client|--skip-pwa) skip_client=1; shift ;;
      --skip-systemd) skip_systemd=1; shift ;;
      --skip-bin) skip_bin=1; shift ;;
      --no-systemctl) no_systemctl=1; shift ;;
      --enable-service) enable_service=1; shift ;;
      --enable-tailscale) enable_tailscale=1; shift ;;
      --with-local-llama|--with-local-llm) with_local_llama=1; shift ;;
      -h|--help)
        cat <<'EOF'
Usage: ./install.sh [OPTIONS]
  --systemd-dir <DIR>   Override systemd user unit dir (default: ~/.config/systemd/user)
  --bin-dir <DIR>       Override CLI shim dir (default: ~/.local/bin)
  --port <PORT>         Loopback gateway port (default: 8443)
  --skip-deps           Skip `uv sync` (use existing .venv)
  --skip-client         Skip `client/` build (`--skip-pwa` alias also accepted)
  --skip-systemd        Skip creating systemd user unit symlink
  --skip-bin            Skip creating ~/.local/bin/agent-tunnel CLI symlink
  --enable-service      Run `systemctl --user enable --now agent-tunnel.service`
  --enable-tailscale    Run `tailscale serve --bg <PORT>`
  --with-local-llm      Also manage optional local companion agent-tunnel-llm.service (alias: --with-local-llama)
EOF
        return 0
        ;;
      *) err "Unknown install option: $1"; return 2 ;;
    esac
  done

  # Pre-flight validation BEFORE mutating anything
  command -v python3 >/dev/null 2>&1 || { err "python3 is required"; return 1; }
  command -v git >/dev/null 2>&1 || { err "git is required"; return 1; }
  local uv_bin
  uv_bin="$(command -v uv || true)"
  if [[ "$skip_deps" -eq 0 && -z "$uv_bin" ]]; then
    err "uv is required (https://docs.astral.sh/uv/)"
    return 1
  fi
  if [[ -z "$uv_bin" ]]; then
    uv_bin="$HOME/.local/bin/uv"
  fi

  local state_existed=0
  [[ -d "$STATE_DIR" ]] && state_existed=1

  INSTALL_IN_PROGRESS=1
  trap run_rollback EXIT INT TERM

  mkdir -p "$STATE_DIR"
  if [[ "$state_existed" -eq 0 ]]; then
    push_rollback "rm -rf '$STATE_DIR'"
  fi

  STAGING_DIR="$STATE_DIR/.staging.$$"
  mkdir -p "$STAGING_DIR" "$STATE_DIR/run" "$STATE_DIR/worktrees" "$STATE_DIR/scratch" "$STATE_DIR/artifacts" "$STATE_DIR/logs" "$STATE_DIR/systemd"

  # Step 1: Python dependencies (localized inside <REPO_ROOT>/.venv)
  if [[ "$skip_deps" -eq 0 ]]; then
    log "Syncing Python environment in $REPO_ROOT/.venv (core + dev + imaging) ..."
    uv --directory "$REPO_ROOT" sync --extra dev --extra imaging
  fi

  # Advisory check for optional media preprocessing tools (video storyboards & PDF thumbnails)
  local missing_media_tools=()
  command -v ffmpeg >/dev/null 2>&1 || missing_media_tools+=(ffmpeg)
  command -v pdftoppm >/dev/null 2>&1 || missing_media_tools+=(poppler-utils)
  if [[ "${#missing_media_tools[@]}" -gt 0 ]]; then
    warn "Optional media tools not found (${missing_media_tools[*]}). For video/PDF previews, install via: sudo apt install ${missing_media_tools[*]}"
  fi

  if [[ "${AGENT_TUNNEL_INSTALL_FAIL_AT:-}" == "after_deps" ]]; then
    err "Injected failure at after_deps"
    return 1
  fi

  # Step 2: Mobile Client bundle (localized inside <REPO_ROOT>/client/dist)
  if [[ "$skip_client" -eq 0 ]]; then
    if command -v npm >/dev/null 2>&1; then
      log "Building React + A2UI Client bundle..."
      "$REPO_ROOT/client/deploy.sh"
    else
      warn "npm not found; skipping client build (API-only mode)"
    fi
  fi

  # Step 3: Stage centralized systemd unit file inside .state/systemd/
  local rendered_unit="$STATE_DIR/systemd/$UNIT_NAME"
  local staged_unit="$STAGING_DIR/$UNIT_NAME"
  local uvicorn_exec="$REPO_ROOT/.venv/bin/uvicorn"
  local server_exec_start
  if [[ -x "$uvicorn_exec" ]]; then
    server_exec_start="$uvicorn_exec backend.main:app --host 127.0.0.1 --port $bind_port --timeout-graceful-shutdown 5"
  else
    server_exec_start="$uv_bin run --offline --no-sync uvicorn backend.main:app --host 127.0.0.1 --port $bind_port --timeout-graceful-shutdown 5"
  fi
  cat > "$staged_unit" <<EOF
[Unit]
Description=agent-tunnel — Headless Multi-Session Agent Orchestrator Server
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$REPO_ROOT
EnvironmentFile=-$REPO_ROOT/.env
Environment=PATH=%h/.local/bin:$STATE_DIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=PYTHONPATH=$REPO_ROOT/server
Environment=AGENT_TUNNEL_CONFIG=$REPO_ROOT/agent-tunnel.toml
Environment=AGENT_TUNNEL_HOME=$STATE_DIR
Environment=AGENT_TUNNEL_BIND_HOST=127.0.0.1
Environment=AGENT_TUNNEL_BIND_PORT=$bind_port
ExecStart=$server_exec_start
Restart=always
RestartSec=3
TimeoutStopSec=10
SuccessExitStatus=143
KillMode=control-group

[Install]
WantedBy=default.target
EOF
  mv -f "$staged_unit" "$rendered_unit"

  local installed_systemd_link=""
  local installed_ntfy_link=""
  local installed_llama_link=""
  local installed_bin_link=""
  local systemd_enabled="false"
  local tailscale_configured="false"

  # Optional Step 3b: Render companion self-contained ntfy unit if .state/bin/ntfy is installed
  # (skip when the 24/7 Edge Gateway already hosts ntfy via [gateway].ntfy_base_url)
  local gateway_handles_ntfy="false"
  if [[ -f "$REPO_ROOT/agent-tunnel.toml" && -f "$REPO_ROOT/config/loader.py" ]]; then
    gateway_handles_ntfy="$(python3 - "$REPO_ROOT/agent-tunnel.toml" "$REPO_ROOT" <<'PY' 2>/dev/null || echo false
import sys
sys.path.insert(0, sys.argv[2])
from config.loader import load_central_config, _merged_gateway_section
cfg = load_central_config(sys.argv[1])
gw = _merged_gateway_section(cfg)
ok = (
    bool(gw.get("enabled", False))
    and bool(gw.get("gateway_enabled", False))
    and bool(str(gw.get("ntfy_base_url") or "").strip())
)
print("true" if ok else "false")
PY
)"
  fi
  local rendered_ntfy_unit=""
  if [[ "$gateway_handles_ntfy" == "true" ]]; then
    log "Skipping desktop $NTFY_UNIT_NAME (hosted 24/7 on [gateway].ntfy_base_url)"
  elif [[ -x "$STATE_DIR/bin/ntfy" ]]; then
    rendered_ntfy_unit="$STATE_DIR/systemd/$NTFY_UNIT_NAME"
    cat > "$STAGING_DIR/$NTFY_UNIT_NAME" <<EOF
[Unit]
Description=agent-tunnel — Self-Hosted ntfy Push Bridge (Loopback)
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$STATE_DIR
ExecStart=$STATE_DIR/bin/ntfy serve --listen-http 127.0.0.1:2586 --cache-file $STATE_DIR/ntfy-cache.db --behind-proxy
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
    mv -f "$STAGING_DIR/$NTFY_UNIT_NAME" "$rendered_ntfy_unit"
  fi

  # Optional Step 3c: Manage local GPU inference companion unit when explicitly requested via --with-local-llm/--with-local-llama
  # (supports both Strata and llama.cpp backends via scripts/llama-server-launch.py)
  local rendered_llm_unit=""
  local has_local_llm_backend=0
  if [[ -x "$STATE_DIR/bin/llama/llama-server" ]]; then
    has_local_llm_backend=1
  elif command -v strata >/dev/null 2>&1 || [[ -x "$HOME/.local/bin/strata" ]]; then
    has_local_llm_backend=1
  fi
  if [[ "$with_local_llama" -eq 1 && "$has_local_llm_backend" -eq 1 ]]; then
    rendered_llm_unit="$STATE_DIR/systemd/$LLM_UNIT_NAME"
    cat > "$STAGING_DIR/$LLM_UNIT_NAME" <<EOF
[Unit]
Description=agent-tunnel — Local GPU Inference Server (Config-Driven Strata / llama.cpp)
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$STATE_DIR
Environment=PATH=%h/.local/bin:$STATE_DIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/bin/python3 $REPO_ROOT/scripts/llama-server-launch.py --config $REPO_ROOT/agent-tunnel.toml
Restart=always
RestartSec=5
TimeoutStopSec=35

[Install]
WantedBy=default.target
EOF
    mv -f "$STAGING_DIR/$LLM_UNIT_NAME" "$rendered_llm_unit"
  fi

  # Step 4: Atomically link systemd unit(s)
  if [[ "$skip_systemd" -eq 0 ]]; then
    installed_systemd_link="$systemd_dir/$UNIT_NAME"
    atomic_symlink "$rendered_unit" "$installed_systemd_link"
    push_rollback "safe_unlink_owned_symlink '$installed_systemd_link'"
    if [[ -n "$rendered_ntfy_unit" ]]; then
      installed_ntfy_link="$systemd_dir/$NTFY_UNIT_NAME"
      atomic_symlink "$rendered_ntfy_unit" "$installed_ntfy_link"
      push_rollback "safe_unlink_owned_symlink '$installed_ntfy_link'"
    fi
    if [[ -n "$rendered_llm_unit" ]]; then
      # Cleanly retire legacy agent-tunnel-llama.service symlink/unit on upgrade so only agent-tunnel-llm.service binds port 8090
      if [[ -L "$systemd_dir/$LEGACY_LLAMA_UNIT_NAME" ]] && unit_belongs_to_state "$systemd_dir" "$LEGACY_LLAMA_UNIT_NAME"; then
        if should_use_systemctl "$systemd_dir" "$no_systemctl"; then
          systemctl --user disable --now "$LEGACY_LLAMA_UNIT_NAME" >/dev/null 2>&1 || true
        fi
        safe_unlink_owned_symlink "$systemd_dir/$LEGACY_LLAMA_UNIT_NAME"
        rm -f "$STATE_DIR/systemd/$LEGACY_LLAMA_UNIT_NAME"
      fi
      installed_llama_link="$systemd_dir/$LLM_UNIT_NAME"
      atomic_symlink "$rendered_llm_unit" "$installed_llama_link"
      push_rollback "safe_unlink_owned_symlink '$installed_llama_link'"
    elif [[ -L "$systemd_dir/$LLM_UNIT_NAME" ]] && unit_belongs_to_state "$systemd_dir" "$LLM_UNIT_NAME"; then
      # Preserve existing managed LLM unit symlink in install-manifest.json on server-only re-installs
      installed_llama_link="$systemd_dir/$LLM_UNIT_NAME"
    fi
    if should_use_systemctl "$systemd_dir" "$no_systemctl"; then
      systemctl --user daemon-reload >/dev/null 2>&1 || true
    fi
  fi

  if [[ "${AGENT_TUNNEL_INSTALL_FAIL_AT:-}" == "after_systemd_link" ]]; then
    err "Injected failure at after_systemd_link"
    return 1
  fi

  # Step 5: Atomically link centralized CLI controller shim
  if [[ "$skip_bin" -eq 0 ]]; then
    installed_bin_link="$bin_dir/agent-tunnel"
    atomic_symlink "$REPO_ROOT/scripts/agent-tunnel-ctl.sh" "$installed_bin_link"
    push_rollback "safe_unlink_owned_symlink '$installed_bin_link'"
  fi

  if [[ "${AGENT_TUNNEL_INSTALL_FAIL_AT:-}" == "after_bin_link" ]]; then
    err "Injected failure at after_bin_link"
    return 1
  fi

  # Step 6: Optional service activation
  if [[ "$enable_service" -eq 1 ]]; then
    should_use_systemctl "$systemd_dir" "$no_systemctl" || { err "Cannot enable service (systemctl unavailable, disabled via --no-systemctl, or custom --systemd-dir)"; return 1; }
    if command -v loginctl >/dev/null 2>&1; then
      loginctl enable-linger "$USER" >/dev/null 2>&1 || true
    fi
    if [[ -n "$installed_ntfy_link" ]]; then
      systemctl --user enable --force --now "$NTFY_UNIT_NAME"
      push_rollback "systemctl --user disable --now '$NTFY_UNIT_NAME' >/dev/null 2>&1 || true"
    fi
    if [[ -n "$installed_llama_link" ]]; then
      systemctl --user enable --force --now "$LLM_UNIT_NAME"
      push_rollback "systemctl --user disable --now '$LLM_UNIT_NAME' >/dev/null 2>&1 || true"
    fi
    systemctl --user enable --force --now "$UNIT_NAME"
    systemd_enabled="true"
    push_rollback "systemctl --user disable --now '$UNIT_NAME' >/dev/null 2>&1 || true"
  fi

  # Step 7: Optional Tailscale Serve registration
  if [[ "$enable_tailscale" -eq 1 ]]; then
    command -v tailscale >/dev/null 2>&1 || { err "tailscale CLI not available"; return 1; }
    tailscale serve --bg "$bind_port"
    tailscale_configured="true"
    push_rollback "tailscale serve --https=443 off >/dev/null 2>&1 || tailscale serve reset >/dev/null 2>&1 || true"
  fi

  # Step 8: Atomically commit install manifest (marks transaction committed)
  if [[ "$systemd_enabled" == "false" ]] && should_use_systemctl "$systemd_dir" "$no_systemctl"; then
    if systemctl --user is-enabled "$UNIT_NAME" >/dev/null 2>&1; then
      systemd_enabled="true"
    fi
  fi
  if [[ "$tailscale_configured" == "false" && -f "$MANIFEST_PATH" ]]; then
    local prev_ts
    prev_ts="$(python3 -c 'import json,sys; print(str(json.load(open(sys.argv[1])).get("tailscale_configured", False)).lower())' "$MANIFEST_PATH" 2>/dev/null || echo false)"
    [[ "$prev_ts" == "true" ]] && tailscale_configured="true"
  fi
  local staged_manifest="$STAGING_DIR/install-manifest.json"
  python3 - "$staged_manifest" "$REPO_ROOT" "$STATE_DIR" "$installed_systemd_link" "$installed_ntfy_link" "$installed_llama_link" "$installed_bin_link" "$bind_port" "$systemd_enabled" "$tailscale_configured" <<'PY'
import json, sys, time
out, repo, state, sysd, ntfyl, llamal, binl, port, sysd_en, ts_en = sys.argv[1:]
manifest = {
    "version": 1,
    "installed_at": time.time(),
    "repo_root": repo,
    "state_dir": state,
    "bind_port": int(port),
    "external_symlinks": [p for p in (sysd, ntfyl, llamal, binl) if p],
    "systemd_unit_link": sysd or None,
    "ntfy_unit_link": ntfyl or None,
    "llm_unit_link": llamal or None,
    "cli_bin_link": binl or None,
    "systemd_enabled": sysd_en == "true",
    "tailscale_configured": ts_en == "true",
}
with open(out, "w", encoding="utf-8") as f:
    json.dump(manifest, f, indent=2)
PY
  mv -f "$staged_manifest" "$MANIFEST_PATH"
  rm -rf "$STAGING_DIR"

  # Transaction committed! Clear rollback trap.
  INSTALL_IN_PROGRESS=0
  trap - EXIT INT TERM

  log "Atomic installation complete!"
  log "  Centralized repo  : $REPO_ROOT"
  log "  Centralized state : $STATE_DIR"
  log "  Install manifest  : $MANIFEST_PATH"
  [[ -n "$installed_systemd_link" ]] && log "  systemd symlink   : $installed_systemd_link -> $rendered_unit"
  [[ -n "$installed_bin_link" ]] && log "  CLI symlink       : $installed_bin_link -> $REPO_ROOT/scripts/agent-tunnel-ctl.sh"
  log "Run './uninstall.sh' (or './uninstall.sh --purge') anytime for clean zero-leftover removal."
}

# ---------------------------------------------------------------------------
# UNINSTALL (Atomic Clean Zero-Leftover Removal)
# ---------------------------------------------------------------------------
cmd_uninstall() {
  local systemd_dir="$DEFAULT_SYSTEMD_DIR"
  local bin_dir="$DEFAULT_BIN_DIR"
  local no_systemctl=0
  local purge_build_artifacts=0
  local purge_repo=0

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --systemd-dir) systemd_dir="$2"; shift 2 ;;
      --bin-dir) bin_dir="$2"; shift 2 ;;
      --no-systemctl) no_systemctl=1; shift ;;
      --purge) purge_build_artifacts=1; shift ;;
      --purge-repo) purge_build_artifacts=1; purge_repo=1; shift ;;
      -h|--help)
        cat <<'EOF'
Usage: ./uninstall.sh [OPTIONS]
  --purge        Also remove .venv, gateway/rust/target, storage/target, client/node_modules, client/dist, and .pytest_cache (leaves clean source)
  --purge-repo   Remove everything including the repository directory itself
  --systemd-dir  Override systemd user unit dir
  --bin-dir      Override CLI shim dir
EOF
        return 0
        ;;
      *) err "Unknown uninstall option: $1"; return 2 ;;
    esac
  done

  log "Starting clean zero-leftover uninstall for $REPO_ROOT..."

  # Read manifest metadata if present
  local manifest_symlinks=()
  local ts_configured="false"
  local sysd_enabled="false"
  if [[ -f "$MANIFEST_PATH" ]]; then
    while IFS= read -r line; do
      [[ -n "$line" ]] && manifest_symlinks+=("$line")
    done < <(python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); print("\n".join(m.get("external_symlinks",[])))' "$MANIFEST_PATH" 2>/dev/null || true)
    ts_configured="$(python3 -c 'import json,sys; print(str(json.load(open(sys.argv[1])).get("tailscale_configured", False)).lower())' "$MANIFEST_PATH" 2>/dev/null || echo false)"
    sysd_enabled="$(python3 -c 'import json,sys; print(str(json.load(open(sys.argv[1])).get("systemd_enabled", False)).lower())' "$MANIFEST_PATH" 2>/dev/null || echo false)"
  fi

  # 1. Stop and disable all managed systemd user services (ONLY when targeting the host default unit dir for this state)
  local touched_host_systemd=0
  if should_use_systemctl "$systemd_dir" "$no_systemctl"; then
    local u
    for u in "$UNIT_NAME" "$NTFY_UNIT_NAME" "$LLM_UNIT_NAME" "$LEGACY_LLAMA_UNIT_NAME"; do
      if ! unit_belongs_to_state "$systemd_dir" "$u"; then
        warn "Skipped stopping $u (belongs to a different state directory)"
        continue
      fi
      if [[ "$sysd_enabled" == "true" ]] || systemctl --user is-active "$u" >/dev/null 2>&1 || systemctl --user is-enabled "$u" >/dev/null 2>&1; then
        log "Stopping and disabling $u..."
        systemctl --user disable --now "$u" >/dev/null 2>&1 || true
        touched_host_systemd=1
      fi
    done
  fi

  # 2. Tear down tailscale serve ONLY if configured by our installer on the live host install
  if [[ "$ts_configured" == "true" && "$no_systemctl" -eq 0 && "$(canon_path "$systemd_dir")" == "$(canon_path "$DEFAULT_SYSTEMD_DIR")" ]] && command -v tailscale >/dev/null 2>&1; then
    log "Removing Tailscale serve registration created by agent-tunnel..."
    tailscale serve --https=443 off >/dev/null 2>&1 || true
  fi

  # 3. Remove all external symlinks recorded in manifest + default locations (strictly ownership-checked)
  local link
  for link in "${manifest_symlinks[@]+"${manifest_symlinks[@]}"}" "$systemd_dir/$UNIT_NAME" "$systemd_dir/$NTFY_UNIT_NAME" "$systemd_dir/$LLM_UNIT_NAME" "$systemd_dir/$LEGACY_LLAMA_UNIT_NAME" "$bin_dir/agent-tunnel"; do
    [[ -n "$link" ]] && safe_unlink_owned_symlink "$link"
  done

  if [[ "$touched_host_systemd" -eq 1 ]] && should_use_systemctl "$systemd_dir" "$no_systemctl"; then
    systemctl --user daemon-reload >/dev/null 2>&1 || true
  fi

  # 4. Detach & prune every Git worktree from target user repos BEFORE deleting .state/
  if [[ -d "$STATE_DIR" ]]; then
    log "Detaching and pruning Git worktrees & Unix sockets..."
    PYTHONPATH="$REPO_ROOT/server" python3 "$REPO_ROOT/server/backend/cleanup.py" --state-dir "$STATE_DIR" >/dev/null || true
    log "Removing centralized state directory: $STATE_DIR"
    rm -rf "$STATE_DIR"
  fi

  # 5. Optional --purge: strip virtualenvs & build artifacts back to clean source tree
  if [[ "$purge_build_artifacts" -eq 1 ]]; then
    log "Purging build artifacts (.venv, gateway/rust/target, storage/target, client/node_modules, client/dist, .pytest_cache, *.tsbuildinfo)..."
    rm -rf "$REPO_ROOT/.venv" "$REPO_ROOT/server/.venv" "$REPO_ROOT/gateway/rust/target" "$REPO_ROOT/storage/target" "$REPO_ROOT/client/node_modules" "$REPO_ROOT/client/dist" "$REPO_ROOT/.pytest_cache"
    rm -f "$REPO_ROOT/client/"*.tsbuildinfo
    find "$REPO_ROOT/server" "$REPO_ROOT/gateway" "$REPO_ROOT/config" -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
  fi

  # 6. Post-uninstall verification audit
  cmd_audit --systemd-dir "$systemd_dir" --bin-dir "$bin_dir" --expect-clean

  if [[ "$purge_repo" -eq 1 ]]; then
    log "Removing repository directory: $REPO_ROOT"
    cd /
    rm -rf "$REPO_ROOT"
  fi

  log "Clean uninstall finished with zero leftovers."
}

# ---------------------------------------------------------------------------
# AUDIT / STATUS / CONTROL
# ---------------------------------------------------------------------------
cmd_audit() {
  local systemd_dir="$DEFAULT_SYSTEMD_DIR"
  local bin_dir="$DEFAULT_BIN_DIR"
  local expect_clean=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --systemd-dir) systemd_dir="$2"; shift 2 ;;
      --bin-dir) bin_dir="$2"; shift 2 ;;
      --expect-clean) expect_clean=1; shift ;;
      *) shift ;;
    esac
  done

  local leftovers=0
  local u
  for u in "$UNIT_NAME" "$NTFY_UNIT_NAME" "$LLM_UNIT_NAME" "$LEGACY_LLAMA_UNIT_NAME"; do
    if [[ -L "$systemd_dir/$u" || -e "$systemd_dir/$u" ]]; then
      [[ "$expect_clean" -eq 1 ]] && { err "Leftover systemd unit: $systemd_dir/$u"; leftovers=$((leftovers + 1)); }
    fi
  done
  if [[ -L "$bin_dir/agent-tunnel" || -e "$bin_dir/agent-tunnel" ]]; then
    [[ "$expect_clean" -eq 1 ]] && { err "Leftover CLI symlink: $bin_dir/agent-tunnel"; leftovers=$((leftovers + 1)); }
  fi
  if [[ -d "$STATE_DIR" ]]; then
    [[ "$expect_clean" -eq 1 ]] && { err "Leftover state dir: $STATE_DIR"; leftovers=$((leftovers + 1)); }
  fi

  if [[ "$expect_clean" -eq 1 ]]; then
    if [[ "$leftovers" -ne 0 ]]; then
      err "Audit failed: $leftovers leftover item(s) detected."
      return 1
    fi
    log "Post-uninstall audit: 0 external symlinks, 0 state files remaining."
    return 0
  fi

  log "Audit for $REPO_ROOT"
  log "  State dir ($STATE_DIR): $([[ -d "$STATE_DIR" ]] && echo 'present' || echo 'absent')"
  log "  Manifest ($MANIFEST_PATH): $([[ -f "$MANIFEST_PATH" ]] && echo 'present' || echo 'absent')"
  log "  systemd link ($systemd_dir/$UNIT_NAME): $([[ -L "$systemd_dir/$UNIT_NAME" ]] && readlink "$systemd_dir/$UNIT_NAME" || echo 'absent')"
  log "  ntfy link ($systemd_dir/$NTFY_UNIT_NAME): $([[ -L "$systemd_dir/$NTFY_UNIT_NAME" ]] && readlink "$systemd_dir/$NTFY_UNIT_NAME" || echo 'absent')"
  log "  llm link ($systemd_dir/$LLM_UNIT_NAME): $([[ -L "$systemd_dir/$LLM_UNIT_NAME" ]] && readlink "$systemd_dir/$LLM_UNIT_NAME" || echo 'absent')"
  log "  CLI link ($bin_dir/agent-tunnel): $([[ -L "$bin_dir/agent-tunnel" ]] && readlink "$bin_dir/agent-tunnel" || echo 'absent')"
}

cmd_deploy() {
  local target="${1:-all}"
  shift || true
  case "$target" in
    server)       exec "$REPO_ROOT/server/deploy.sh" "$@" ;;
    gateway|hook) exec "$REPO_ROOT/gateway/deploy.sh" "$@" ;;
    storage)      exec "$REPO_ROOT/storage/deploy.sh" "$@" ;;
    client)       exec "$REPO_ROOT/client/deploy.sh" "$@" ;;
    all)
      "$REPO_ROOT/client/deploy.sh"
      "$REPO_ROOT/server/deploy.sh" --skip-deps "$@"
      local gw_enabled="true"
      local stg_enabled="false"
      if [[ -f "$REPO_ROOT/agent-tunnel.toml" && -f "$REPO_ROOT/config/loader.py" ]]; then
        gw_enabled="$(python3 "$REPO_ROOT/config/loader.py" --config "$REPO_ROOT/agent-tunnel.toml" --get gateway.enabled 2>/dev/null || true)"
        if [[ -z "$gw_enabled" ]]; then
          gw_enabled="$(python3 "$REPO_ROOT/config/loader.py" --config "$REPO_ROOT/agent-tunnel.toml" --get hook.enabled 2>/dev/null || echo true)"
        fi
        stg_enabled="$(python3 "$REPO_ROOT/config/loader.py" --config "$REPO_ROOT/agent-tunnel.toml" --get storage.enabled 2>/dev/null || echo false)"
      fi
      if [[ "${gw_enabled,,}" != "false" && "$gw_enabled" != "0" ]]; then
        "$REPO_ROOT/gateway/deploy.sh"
      else
        log "Skipping gateway/ deployment ([gateway].enabled = false)"
      fi
      if [[ "${stg_enabled,,}" == "true" || "$stg_enabled" == "1" ]]; then
        "$REPO_ROOT/storage/deploy.sh"
      else
        log "Skipping storage/ deployment ([storage].enabled = false)"
      fi
      ;;
    *)
      err "Unknown deploy target: $target (expected: server | gateway | storage | client | all)"
      return 2
      ;;
  esac
}

cmd_llm() {
  local action="${1:-list}"
  shift || true
  local cfg_file="$REPO_ROOT/agent-tunnel.toml"

  case "$action" in
    list)
      python3 - "$cfg_file" "$REPO_ROOT" <<'PY'
import json, pathlib, sys, urllib.request
sys.path.insert(0, sys.argv[2])
from config.loader import load_central_config, resolve_llama_launch_spec

cfg_path = pathlib.Path(sys.argv[1])
repo_root = pathlib.Path(sys.argv[2])
if not cfg_path.is_file():
    sys.exit(f"ERROR: Config file not found: {cfg_path}")
cfg = load_central_config(cfg_path, start_dir=repo_root)
llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
active = str(llm.get("model") or "").strip()
models = llm.get("models") if isinstance(llm.get("models"), dict) else {}

live_alias = None
live_service = None
live_notes = []
base_url = str(llm.get("base_url") or "http://127.0.0.1:8090/v1").rstrip("/")
root_url = base_url[:-3] if base_url.endswith("/v1") else base_url
try:
    with urllib.request.urlopen(root_url + "/props", timeout=2) as r:
        live_alias = json.loads(r.read().decode()).get("model_alias")
except Exception:
    pass
try:
    with urllib.request.urlopen(root_url + "/health", timeout=2) as r:
        h = json.loads(r.read().decode())
        live_service = h.get("service")
        if not live_alias and h.get("model"):
            live_alias = h.get("model")
        if h.get("loaded") is False:
            live_notes.append("standby")
except Exception:
    pass
try:
    with urllib.request.urlopen(root_url + "/v1/status", timeout=2) as r:
        st = json.loads(r.read().decode())
        if isinstance(st, dict):
            if not live_service and st.get("service"):
                live_service = st.get("service")
            vis = st.get("vision") if isinstance(st.get("vision"), dict) else {}
            if vis.get("enabled") and vis.get("available"):
                live_notes.append("vision")
            timings = st.get("last_timings") if isinstance(st.get("last_timings"), dict) else {}
            tps = timings.get("predicted_per_second")
            if isinstance(tps, (int, float)) and tps > 0:
                live_notes.append(f"{float(tps):.1f} tok/s")
            gpu = (st.get("machine") or {}).get("gpu") if isinstance(st.get("machine"), dict) else None
            if isinstance(gpu, dict) and gpu.get("used_mib") and gpu.get("total_mib"):
                live_notes.append(f"GPU {float(gpu['used_mib'])/1024:.1f}/{float(gpu['total_mib'])/1024:.0f} GiB")
except Exception:
    pass

meta_bits = ([live_service] if live_service else []) + live_notes
live_label = f"{live_alias} ({', '.join(meta_bits)})" if (live_alias and meta_bits) else (live_alias or "(offline)")
print(f"Config file : {cfg_path}")
print(f"Configured  : {active or '(unset)'}")
print(f"Live server : {live_label}")
print()
if not models:
    print("No [llm.models.*] profiles defined in agent-tunnel.toml.")
    sys.exit(0)
for name in sorted(models.keys()):
    mark = "*" if name == active else " "
    try:
        spec = resolve_llama_launch_spec(cfg, repo_root=repo_root, profile_override=name)
    except ValueError as exc:
        print(f" {mark} {name:38s} INVALID ({exc})")
        continue
    backend = spec.get("backend", "llama")
    gguf = pathlib.Path(spec["gguf"]) if spec.get("gguf") else None
    if backend == "strata":
        scfg = pathlib.Path(spec["strata_config"]) if spec.get("strata_config") else None
        exists = "OK" if (scfg and scfg.is_file() and (gguf is None or gguf.is_file())) else "MISSING"
    else:
        exists = "OK" if (gguf and gguf.is_file()) else "MISSING"
    extras = [backend]
    if spec.get("model_draft"):
        d_ok = pathlib.Path(spec["model_draft"]).is_file()
        extras.append("draft" if d_ok else "draft:MISSING")
    if spec.get("mmproj"):
        m_ok = pathlib.Path(spec["mmproj"]).is_file()
        extras.append("vision" if m_ok else "vision:MISSING")
    extra_str = f" [{', '.join(extras)}]" if extras else ""
    print(f" {mark} {name:38s} ctx={spec['context_limit']:<8d} {exists:7s}{extra_str}")
PY
      ;;
    use)
      local target_profile="${1:-}"
      [[ -n "$target_profile" ]] || { err "Usage: agent-tunnel llm use <profile> [--no-restart] [--llm-only] [--with-server]"; return 2; }
      shift
      # Default: restart both llama + server. The server derives the local
      # agent id/label (Settings.local_agent_id) from [llm].model at startup,
      # so a llama-only restart would leave @qwen4/@glimmer labels stale.
      local do_restart=1
      local restart_server=1
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --no-restart) do_restart=0; shift ;;
          --llm-only|--llama-only) restart_server=0; shift ;;
          --with-server) restart_server=1; shift ;;
          *) err "Unknown option for llm use: $1"; return 2 ;;
        esac
      done
      python3 - "$cfg_file" "$REPO_ROOT" "$target_profile" <<'PY'
import json, os, pathlib, re, shutil, sys, tomllib
sys.path.insert(0, sys.argv[2])
from config.loader import load_central_config, resolve_llama_launch_spec

cfg_path = pathlib.Path(sys.argv[1])
repo_root = pathlib.Path(sys.argv[2])
target = sys.argv[3].strip()

if not cfg_path.is_file():
    sys.exit(f"ERROR: Config file not found: {cfg_path}")

cfg = load_central_config(cfg_path, start_dir=repo_root)
try:
    spec = resolve_llama_launch_spec(cfg, repo_root=repo_root, profile_override=target)
except ValueError as exc:
    sys.exit(f"ERROR: {exc}")

backend = spec.get("backend", "llama")
if not spec.get("bin") or not pathlib.Path(spec["bin"]).is_file() or not os.access(spec["bin"], os.X_OK):
    sys.exit(f"ERROR: {backend} binary missing or not executable: {spec.get('bin')}")
if backend == "strata":
    scfg = spec.get("strata_config")
    if not scfg or not pathlib.Path(scfg).is_file():
        sys.exit(f"ERROR: Strata run config missing on disk for '{target}': {scfg}")
    if spec.get("gguf") and not pathlib.Path(spec["gguf"]).is_file():
        sys.exit(f"ERROR: Model GGUF missing on disk for '{target}': {spec.get('gguf')}")
else:
    if not spec.get("gguf") or not pathlib.Path(spec["gguf"]).is_file():
        sys.exit(f"ERROR: Model GGUF missing on disk for '{target}': {spec.get('gguf')}")
for opt_key in ("mmproj", "model_draft"):
    opt_val = spec.get(opt_key)
    if opt_val and not pathlib.Path(opt_val).is_file():
        sys.exit(f"ERROR: Configured {opt_key} missing on disk for '{target}': {opt_val}")

canonical_name = spec["model"]
text = cfg_path.read_text(encoding="utf-8")
lines = text.splitlines(keepends=True)
section_re = re.compile(r"^\s*\[\s*([^\[\]#]+?)\s*\]\s*(?:#.*)?$")
model_re = re.compile(r"^(\s*model\s*=\s*).*?(\s*(?:#.*)?)$")

in_llm = False
updated = False
out = []
for line in lines:
    m_sec = section_re.match(line)
    if m_sec:
        in_llm = (m_sec.group(1).strip() == "llm")
        out.append(line)
        continue
    if in_llm and not updated:
        m_mod = model_re.match(line.rstrip("\r\n"))
        if m_mod:
            nl = "\r\n" if line.endswith("\r\n") else "\n"
            out.append(f"{m_mod.group(1)}{json.dumps(canonical_name)}{m_mod.group(2)}{nl}")
            updated = True
            continue
    out.append(line)

if not updated:
    sys.exit("ERROR: Could not find `model = ...` inside `[llm]` section of agent-tunnel.toml")

new_text = "".join(out)
# Validate rewritten TOML before touching disk
parsed = tomllib.loads(new_text)
if (parsed.get("llm") or {}).get("model") != canonical_name:
    sys.exit("ERROR: Rewritten TOML verification failed")

orig_mode = cfg_path.stat().st_mode & 0o777
tmp = cfg_path.with_suffix(".toml.tmp")
fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, orig_mode)
try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new_text)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, orig_mode)
    tmp.replace(cfg_path)
except Exception:
    tmp.unlink(missing_ok=True)
    raise
print(f"Updated [llm].model = {json.dumps(canonical_name)} in {cfg_path}")
PY
      if [[ "$do_restart" -eq 1 ]]; then
        log "Restarting $LLM_UNIT_NAME to load '$target_profile'..."
        systemctl --user restart "$LLM_UNIT_NAME"
        if [[ "$restart_server" -eq 1 ]]; then
          log "Restarting $UNIT_NAME to reload model metadata (local agent id/label)..."
          systemctl --user restart "$UNIT_NAME"
        else
          log "Tip: run 'agent-tunnel restart' to also refresh server/ metadata (local agent id/label)."
        fi
      fi
      ;;
    cmd)
      python3 "$REPO_ROOT/scripts/llama-server-launch.py" --config "$cfg_file" --dry-run "$@"
      ;;
    start)   systemctl --user start "$LLM_UNIT_NAME" ;;
    stop)    systemctl --user stop "$LLM_UNIT_NAME" ;;
    restart) systemctl --user restart "$LLM_UNIT_NAME" ;;
    status)  systemctl --user status "$LLM_UNIT_NAME" --no-pager ;;
    logs)    journalctl --user -u "$LLM_UNIT_NAME" -f ;;
    *)
      cat <<'EOF'
Usage: agent-tunnel llm <command>
  list                          List configured [llm.models.*] profiles & active/live model
  use <profile> [--no-restart] [--llm-only]
                                Switch [llm].model in agent-tunnel.toml and restart LLM + server
  cmd [--profile <name>]        Print resolved local LLM server command line
  start|stop|restart|status|logs Control agent-tunnel-llm.service
EOF
      ;;
  esac
}

cmd_setup_browser_mcp() {
  local target_dir="$STATE_DIR/playwright-mcp"
  local npm_bin=""
  # Prefer Node 24+ from nvm if available, else system npm
  local nvm_base="${NVM_DIR:-$HOME/.nvm}/versions/node"
  if [[ -d "$nvm_base" ]]; then
    local cand
    for cand in $(ls -1v "$nvm_base" 2>/dev/null | tac); do
      if [[ -x "$nvm_base/$cand/bin/npm" ]]; then
        export PATH="$nvm_base/$cand/bin:$PATH"
        npm_bin="$nvm_base/$cand/bin/npm"
        break
      fi
    done
  fi
  if [[ -z "$npm_bin" ]]; then
    npm_bin="$(command -v npm || true)"
  fi
  [[ -n "$npm_bin" ]] || { err "npm not found (install Node.js 20+ first)"; return 1; }

  log "Installing @playwright/mcp into $target_dir ..."
  mkdir -p "$target_dir"
  if [[ ! -f "$target_dir/package.json" ]]; then
    printf '{\n  "name": "agent-tunnel-playwright-mcp",\n  "private": true\n}\n' > "$target_dir/package.json"
  fi
  "$npm_bin" --prefix "$target_dir" install --no-audit --no-fund @playwright/mcp
  local cli_js="$target_dir/node_modules/@playwright/mcp/cli.js"
  if [[ ! -f "$cli_js" ]]; then
    err "Install finished but $cli_js was not found"
    return 1
  fi
  log "Playwright MCP ready: $cli_js"
  if ! command -v google-chrome-stable >/dev/null 2>&1 && ! command -v google-chrome >/dev/null 2>&1 && ! command -v chromium >/dev/null 2>&1 && ! command -v chromium-browser >/dev/null 2>&1; then
    warn "No system Chrome/Chromium binary found on PATH. Install Chrome/Chromium or run 'npx playwright install chrome'."
  fi
}

cmd_doctor() {
  local cfg_file="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
  local py_bin="$REPO_ROOT/.venv/bin/python"
  [[ -x "$py_bin" ]] || py_bin="python3"
  PYTHONPATH="$REPO_ROOT:$REPO_ROOT/server" "$py_bin" - "$cfg_file" "$REPO_ROOT" "$STATE_DIR" <<'PY'
import json, os, pathlib, shutil, subprocess, sys, urllib.request
from config.loader import load_central_config, resolve_llama_launch_spec, resolve_server_settings

cfg_path = pathlib.Path(sys.argv[1])
repo_root = pathlib.Path(sys.argv[2])
state_dir = pathlib.Path(sys.argv[3])

fails = 0
warns = 0

def ok(msg: str) -> None:
    print(f"  [OK]   {msg}")

def warn(msg: str) -> None:
    global warns
    warns += 1
    print(f"  [WARN] {msg}")

def fail(msg: str) -> None:
    global fails
    fails += 1
    print(f"  [FAIL] {msg}")

def info(msg: str) -> None:
    print(f"  [INFO] {msg}")

def fetch_json(url: str, timeout: float = 2.5, headers: dict | None = None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8", errors="replace"))

def unit_state(unit: str, user: bool = True) -> str:
    cmd = ["systemctl"] + (["--user"] if user else []) + ["is-active", unit]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        return (p.stdout or p.stderr or "unknown").strip()
    except Exception:
        return "unavailable"

print("=== agent-tunnel 4-Tier Health & Monitoring Check ===")
print(f"Repo  : {repo_root}")
print(f"State : {state_dir}")
if cfg_path.is_file():
    ok(f"Config loaded: {cfg_path}")
    cfg = load_central_config(cfg_path, start_dir=repo_root)
    srv_settings = resolve_server_settings(cfg, repo_root=cfg_path.parent)
else:
    warn(f"Config not found at {cfg_path} (copy agent-tunnel.example.toml -> agent-tunnel.toml)")
    cfg = {}
    srv_settings = {}

# 1. Desktop Server
print("\n[1/6] Desktop Orchestrator (server/)")
srv_unit = unit_state("agent-tunnel.service", user=True)
bind_host = str(srv_settings.get("bind_host") or "127.0.0.1")
bind_port = int(srv_settings.get("bind_port") or 8443)
probe_host = "127.0.0.1" if bind_host in ("0.0.0.0", "::", "") else bind_host
try:
    _, h = fetch_json(f"http://{probe_host}:{bind_port}/api/v1/health")
    ok(
        f"server live on {probe_host}:{bind_port} (systemd={srv_unit}, sessions={h.get('active_sessions')}, "
        f"seq={h.get('latest_seq')}, sleep_inhibited={h.get('sleep_inhibited')})"
    )
except Exception as exc:
    fail(f"server unreachable at http://{probe_host}:{bind_port}/api/v1/health (systemd={srv_unit}): {exc}")

# 2. Local GPU LLM
print("\n[2/6] Local GPU LLM (Strata / llama.cpp)")
llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
if not llm.get("enabled", False) or not str(llm.get("base_url") or "").strip():
    info("Local/external LLM disabled in [llm] (running cloud-only mode)")
else:
    llm_unit = unit_state("agent-tunnel-llm.service", user=True)
    base_url = str(llm.get("base_url")).rstrip("/")
    root_url = base_url[:-3] if base_url.endswith("/v1") else base_url
    api_key = str(llm.get("api_key") or "").strip()
    hdrs = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    vision_cfg = bool(srv_settings.get("local_llm_vision", False))
    try:
        spec = resolve_llama_launch_spec(cfg, repo_root=repo_root)
        info(f"Configured profile='{spec['model']}' backend='{spec['backend']}' local_llm_vision={vision_cfg}")
    except Exception as exc:
        warn(f"LLM profile resolution warning: {exc}")
    try:
        _, lh = fetch_json(f"{root_url}/health", headers=hdrs)
        bits = [f"systemd={llm_unit}", f"service={lh.get('service') or 'llama'}"]
        if isinstance(lh.get("loaded"), bool):
            bits.append("loaded" if lh["loaded"] else "standby")
        try:
            _, st = fetch_json(f"{root_url}/v1/status", headers=hdrs)
            if isinstance(st, dict):
                vis = st.get("vision") if isinstance(st.get("vision"), dict) else {}
                if vis.get("enabled") and vis.get("available"):
                    bits.append("vision=ready")
                timings = st.get("last_timings") if isinstance(st.get("last_timings"), dict) else {}
                if timings.get("predicted_per_second"):
                    bits.append(f"decode={float(timings['predicted_per_second']):.1f} tok/s")
                if timings.get("prompt_per_second"):
                    bits.append(f"prefill={float(timings['prompt_per_second']):.1f} tok/s")
                gpu = (st.get("machine") or {}).get("gpu") if isinstance(st.get("machine"), dict) else None
                if isinstance(gpu, dict) and gpu.get("used_mib") and gpu.get("total_mib"):
                    bits.append(
                        f"GPU={float(gpu['used_mib'])/1024:.1f}/{float(gpu['total_mib'])/1024:.0f} GiB "
                        f"{gpu.get('temp_c', '?')}C"
                    )
        except Exception:
            pass
        ok(f"LLM online at {root_url} ({', '.join(bits)})")
    except Exception as exc:
        fail(f"LLM unreachable at {root_url}/health (systemd={llm_unit}): {exc}")

# 3. 24/7 Edge Gateway
print("\n[3/6] 24/7 Edge Staging Gateway (gateway/)")
gw = cfg.get("gateway") if isinstance(cfg.get("gateway"), dict) else {}
if not gw.get("enabled", False):
    info("Gateway tier disabled ([gateway].enabled = false)")
else:
    gw_url = str(gw.get("public_url") or "").strip().rstrip("/")
    gw_rt = str(gw.get("runtime") or "python")
    if not gw_url:
        warn("Gateway enabled but [gateway].public_url is empty")
    else:
        try:
            _, gh = fetch_json(f"{gw_url}/api/v1/health", timeout=4.0)
            ok(f"Gateway live at {gw_url} (configured_runtime={gw_rt}, status={gh.get('status') or 'ok'})")
        except Exception as exc:
            fail(f"Gateway unreachable at {gw_url}/api/v1/health: {exc}")

# 4. Media Storage Tier
print("\n[4/6] Media & File Storage Tier (storage/)")
stg = cfg.get("storage") if isinstance(cfg.get("storage"), dict) else {}
if not stg.get("enabled", False):
    info("Storage tier disabled ([storage].enabled = false; using local server media fallback)")
else:
    stg_url = str(stg.get("lan_url") or stg.get("public_url") or "").strip().rstrip("/")
    if not stg_url:
        warn("Storage enabled but neither [storage].lan_url nor public_url is set")
    else:
        try:
            _, sh = fetch_json(f"{stg_url}/healthz", timeout=3.0)
            used_mb = float(sh.get("disk_used_bytes") or 0) / (1024.0 * 1024.0)
            max_gb = float(sh.get("max_disk_bytes") or 0) / (1024.0 ** 3)
            sess_n = sh.get("sessions_count")
            disk_str = f"{used_mb:.1f} MiB / {max_gb:.0f} GiB" if max_gb > 0 else f"{used_mb:.1f} MiB"
            ok(
                f"Storage live at {stg_url} (status={sh.get('status') or 'ok'}, "
                f"disk={disk_str}, sessions={sess_n}, public={stg.get('public_url') or 'unset'})"
            )
        except Exception as exc:
            fail(f"Storage unreachable at {stg_url}/healthz: {exc}")

# 5. Agent CLIs & Media Toolchain
print("\n[5/6] Agent CLIs, Browser MCP & Media Toolchain")
for label, cfg_key, default_bin in (
    ("Antigravity (agy)", "agy_bin", "agy"),
    ("Codex", "codex_bin", "codex"),
    ("DeepSeek Harness (dsh)", "dsh_bin", "dsh"),
    ("OpenCode", "opencode_bin", "opencode"),
):
    raw = str(srv_settings.get(cfg_key) or default_bin)
    resolved = raw if (pathlib.Path(raw).is_file() and os.access(raw, os.X_OK)) else shutil.which(raw)
    if resolved:
        ok(f"{label}: {resolved}")
    else:
        info(f"{label}: not installed ({raw})")

pw_cli = state_dir / "playwright-mcp" / "node_modules" / "@playwright" / "mcp" / "cli.js"
if pw_cli.is_file():
    ok(f"Playwright Browser MCP (@deepseek): {pw_cli}")
else:
    info("Playwright Browser MCP: not installed (optional; run 'agent-tunnel setup-browser-mcp')")

for tool, pkg in (("ffmpeg", "ffmpeg"), ("pdftoppm", "poppler-utils")):
    found = shutil.which(tool)
    if found:
        ok(f"Media tool {tool}: {found}")
    else:
        warn(f"Media tool {tool} missing (install via: sudo apt install {pkg})")
try:
    import PIL  # type: ignore[import-not-found]
    ok(f"Python Pillow: {PIL.__version__}")
except Exception:
    warn("Python Pillow not installed in venv (run 'uv sync --extra imaging' or './install.sh')")

# 6. Sleep/Wake Host Readiness
print("\n[6/6] Sleep/Wake & Pre-Sleep Safeguards")
pwr = (cfg.get("server") or {}).get("power") if isinstance(cfg.get("server"), dict) else {}
tmpfs = str((pwr or {}).get("vram_tmpfs_path") or "/run/nvidia-vram")
if pathlib.Path(tmpfs).is_dir():
    ok(f"VRAM tmpfs directory present: {tmpfs}")
else:
    info(f"VRAM tmpfs not mounted at {tmpfs} (run 'sudo ./server/scripts/enable_sleep_wake.sh' if using S3 sleep)")
def unit_enabled(unit: str, user: bool = False) -> str:
    cmd = ["systemctl"] + (["--user"] if user else []) + ["is-enabled", unit]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=3)
        return (p.stdout or p.stderr or "unknown").strip()
    except Exception:
        return "unavailable"

presleep = unit_enabled("agent-tunnel-strata-presleep.service", user=False)
wol_svc = unit_enabled("agent-tunnel-wol.service", user=False)
info(f"System sleep/wake units: strata-presleep={presleep}, wol={wol_svc}")

print(f"\nSummary: {fails} failure(s), {warns} warning(s)")
sys.exit(1 if fails else 0)
PY
}

cmd_main() {
  local subcmd="${1:-help}"
  shift || true
  case "$subcmd" in
    install)           cmd_install "$@" ;;
    uninstall)         cmd_uninstall "$@" ;;
    deploy)            cmd_deploy "$@" ;;
    llm)               cmd_llm "$@" ;;
    doctor|monitor)    cmd_doctor "$@" ;;
    setup-browser-mcp) cmd_setup_browser_mcp "$@" ;;
    migrate-state)     python3 "$REPO_ROOT/scripts/migrate-state.py" "$@" ;;
    audit)             cmd_audit "$@" ;;
    start)             systemctl --user start "$UNIT_NAME" ;;
    stop)              systemctl --user stop "$UNIT_NAME" ;;
    restart)           systemctl --user restart "$UNIT_NAME" ;;
    status)
      systemctl --user status "$UNIT_NAME" --no-pager || cmd_audit
      if [[ -L "$DEFAULT_SYSTEMD_DIR/$LLM_UNIT_NAME" ]]; then
        echo ""
        systemctl --user status "$LLM_UNIT_NAME" --no-pager || true
      fi
      echo ""
      log "Tip: run 'agent-tunnel doctor' for full 4-tier health, LLM tok/s, Vision & toolchain monitoring."
      ;;
    logs)              journalctl --user -u "$UNIT_NAME" -f ;;
    *)
      cat <<'EOF'
agent-tunnel centralized controller

Commands:
  install [opts]         Atomically install deps (incl. imaging), build client, link systemd & CLI shim
  uninstall [opts]       Atomically stop service, prune Git worktrees, remove symlinks & .state/
  deploy [server|gateway|storage|client|all]
                         Deploy individual component(s) using centralized agent-tunnel.toml
  llm [list|use|cmd|start|stop|restart|status|logs]
                         Manage and swap config-driven local GPU models (Strata / llama.cpp)
  doctor | monitor       Run live 4-tier health check (server, LLM tok/s/vision, gateway, storage, tools)
  setup-browser-mcp      Install optional local @playwright/mcp headless browser for @deepseek
  migrate-state [opts]   Safely migrate mutable state from <repo>/.state to XDG (~/.local/state/agent-tunnel)
  audit                  Report exact centralized state & external symlink footprint
  start|stop|restart|status|logs Control server systemd user service
EOF
      ;;
  esac
}

cmd_main "$@"
