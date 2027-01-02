#!/usr/bin/env bash
set -Eeuo pipefail

# Standalone deployment script for the `server/` component.
# Supports local deployment OR pushing `server/` + centralized `agent-tunnel.toml` to a remote Linux host.
#
# Usage:
#   ./server/deploy.sh [--config agent-tunnel.toml] [--skip-deps] [--enable-service] [--with-local-llm] [--restart]
#   ./server/deploy.sh --ssh user@gpu-box [--remote-dir ~/agent-tunnel-server] [--enable-service]

SERVER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$SERVER_DIR/../agent-tunnel.example.toml" ]]; then
  REPO_ROOT="$(cd "$SERVER_DIR/.." && pwd)"
else
  REPO_ROOT="$SERVER_DIR"
fi

CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
SSH_TARGET=""
REMOTE_DIR="~/agent-tunnel-server"
SKIP_DEPS=0
ENABLE_SERVICE=0
RESTART_SERVICE=0
WITH_LOCAL_LLM=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG_FILE="$2"; shift 2 ;;
    --ssh) SSH_TARGET="$2"; shift 2 ;;
    --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
    --skip-deps) SKIP_DEPS=1; shift ;;
    --enable-service) ENABLE_SERVICE=1; shift ;;
    --restart) RESTART_SERVICE=1; shift ;;
    --with-local-llm|--with-local-llama) WITH_LOCAL_LLM=1; shift ;;
    -h|--help)
      sed -n '3,10p' "$0"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

log() { printf '[agent-tunnel/server] %s\n' "$*"; }

# Remote standalone deployment: copy ONLY server/ + centralized config to remote host
if [[ -n "$SSH_TARGET" ]]; then
  log "Deploying self-contained server/ to ${SSH_TARGET}:${REMOTE_DIR} ..."
  ssh -o BatchMode=yes "$SSH_TARGET" "mkdir -p ${REMOTE_DIR}"
  tar -C "$SERVER_DIR" --exclude='.venv' --exclude='.state' --exclude='__pycache__' --exclude='.pytest_cache' -cf - . \
    | ssh -o BatchMode=yes "$SSH_TARGET" "tar -C ${REMOTE_DIR} -xf -"
  if [[ -f "$CONFIG_FILE" ]]; then
    scp -o BatchMode=yes "$CONFIG_FILE" "${SSH_TARGET}:${REMOTE_DIR}/agent-tunnel.toml"
  fi
  REMOTE_ARGS=()
  [[ "$SKIP_DEPS" -eq 1 ]] && REMOTE_ARGS+=(--skip-deps)
  [[ "$ENABLE_SERVICE" -eq 1 ]] && REMOTE_ARGS+=(--enable-service)
  [[ "$RESTART_SERVICE" -eq 1 ]] && REMOTE_ARGS+=(--restart)
  ssh -o BatchMode=yes "$SSH_TARGET" "bash ${REMOTE_DIR}/deploy.sh ${REMOTE_ARGS[*]:-}"
  exit 0
fi

# Local deployment
if [[ -f "$REPO_ROOT/scripts/agent-tunnel-ctl.sh" ]]; then
  CTL_ARGS=(install --skip-client)
  [[ "$SKIP_DEPS" -eq 1 ]] && CTL_ARGS+=(--skip-deps)
  [[ "$ENABLE_SERVICE" -eq 1 ]] && CTL_ARGS+=(--enable-service)
  [[ "$WITH_LOCAL_LLM" -eq 1 ]] && CTL_ARGS+=(--with-local-llm)
  log "Installing server via monorepo controller..."
  "$REPO_ROOT/scripts/agent-tunnel-ctl.sh" "${CTL_ARGS[@]}"
  if [[ "$RESTART_SERVICE" -eq 1 ]]; then
    systemctl --user restart agent-tunnel.service
  fi
  exit 0
fi

# Pure standalone deployment (when server/ was copied independently without root scripts/)
UV_BIN="$(command -v uv || echo "$HOME/.local/bin/uv")"
if [[ "$SKIP_DEPS" -eq 0 ]]; then
  log "Syncing standalone Python env in ${SERVER_DIR}/.venv ..."
  "$UV_BIN" --directory "$SERVER_DIR" sync --extra imaging
fi

BIND_HOST="127.0.0.1"
BIND_PORT="8443"
LOADER="$REPO_ROOT/config/loader.py"
if [[ -f "$CONFIG_FILE" && -f "$LOADER" ]]; then
  BIND_HOST="$(python3 "$LOADER" --config "$CONFIG_FILE" --get server.bind_host || true)"
  BIND_PORT="$(python3 "$LOADER" --config "$CONFIG_FILE" --get server.bind_port || true)"
  BIND_HOST="${BIND_HOST:-127.0.0.1}"
  BIND_PORT="${BIND_PORT:-8443}"
fi

STATE_DIR="${AGENT_TUNNEL_HOME:-}"
if [[ -z "$STATE_DIR" && -f "$CONFIG_FILE" && -f "$LOADER" ]]; then
  STATE_DIR="$(python3 "$LOADER" --config "$CONFIG_FILE" --state-dir 2>/dev/null || true)"
fi
STATE_DIR="${STATE_DIR:-$SERVER_DIR/.state}"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
mkdir -p "$STATE_DIR/systemd" "$UNIT_DIR"
UNIT_PATH="$STATE_DIR/systemd/agent-tunnel.service"
UVICORN_EXEC="$SERVER_DIR/.venv/bin/uvicorn"
if [[ -x "$UVICORN_EXEC" ]]; then
  SERVER_EXEC_START="$UVICORN_EXEC backend.main:app --host $BIND_HOST --port $BIND_PORT --timeout-graceful-shutdown 5"
else
  SERVER_EXEC_START="$UV_BIN --directory $SERVER_DIR run --offline --no-sync uvicorn backend.main:app --host $BIND_HOST --port $BIND_PORT --timeout-graceful-shutdown 5"
fi
cat > "$UNIT_PATH" <<EOF
[Unit]
Description=agent-tunnel — Headless Multi-Session Agent Orchestrator Server
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=$SERVER_DIR
EnvironmentFile=-$SERVER_DIR/.env
Environment=PATH=%h/.local/bin:$STATE_DIR/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
Environment=AGENT_TUNNEL_HOME=$STATE_DIR
Environment=AGENT_TUNNEL_CONFIG=$CONFIG_FILE
ExecStart=$SERVER_EXEC_START
Restart=always
RestartSec=3
TimeoutStopSec=10
SuccessExitStatus=143
KillMode=control-group

[Install]
WantedBy=default.target
EOF

ln -sfn "$UNIT_PATH" "$UNIT_DIR/agent-tunnel.service"
systemctl --user daemon-reload || true
if [[ "$ENABLE_SERVICE" -eq 1 ]]; then
  systemctl --user enable --now agent-tunnel.service
elif [[ "$RESTART_SERVICE" -eq 1 ]]; then
  systemctl --user restart agent-tunnel.service
fi
log "Standalone server staged at ${SERVER_DIR} (unit: ${UNIT_PATH})."
