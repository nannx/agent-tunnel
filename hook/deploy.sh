#!/usr/bin/env bash
set -Eeuo pipefail

# Standalone deployment script for the `hook/` Wake-on-LAN component.
# Reads centralized `agent-tunnel.toml` and deploys ONLY `hook/` (+ config) to the target host over SSH,
# or installs locally with `--local`.
#
# Usage:
#   ./hook/deploy.sh [--config agent-tunnel.toml] [--ssh user@host]
#   ./hook/deploy.sh --local [--config agent-tunnel.toml]

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$HOOK_DIR/../agent-tunnel.example.toml" ]]; then
  REPO_ROOT="$(cd "$HOOK_DIR/.." && pwd)"
else
  REPO_ROOT="$HOOK_DIR"
fi

CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
SSH_TARGET=""
REMOTE_DIR="~/agent-tunnel-hook"
LOCAL_MODE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG_FILE="$2"; shift 2 ;;
    --ssh) SSH_TARGET="$2"; shift 2 ;;
    --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
    --local) LOCAL_MODE=1; shift ;;
    -h|--help)
      sed -n '3,10p' "$0"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

log() { printf '[agent-tunnel/hook] %s\n' "$*"; }

LOADER="$REPO_ROOT/config/loader.py"
if [[ "$LOCAL_MODE" -eq 0 && -z "$SSH_TARGET" && -f "$CONFIG_FILE" && -f "$LOADER" ]]; then
  SSH_TARGET="$(python3 "$LOADER" --config "$CONFIG_FILE" --get hook.ssh_target || true)"
fi

if [[ "$LOCAL_MODE" -eq 1 || -z "$SSH_TARGET" ]]; then
  log "Installing hook/ locally..."
  if [[ -f "$CONFIG_FILE" ]]; then
    exec bash "$HOOK_DIR/install.sh" --config "$CONFIG_FILE"
  else
    exec bash "$HOOK_DIR/install.sh"
  fi
fi

log "Deploying self-contained hook/ to ${SSH_TARGET}:${REMOTE_DIR} ..."
ssh -o BatchMode=yes "$SSH_TARGET" "mkdir -p ${REMOTE_DIR}"
scp -o BatchMode=yes "$HOOK_DIR/pi_wake_server.py" "$HOOK_DIR/install.sh" "${SSH_TARGET}:${REMOTE_DIR}/"
if [[ -f "$CONFIG_FILE" ]]; then
  scp -o BatchMode=yes "$CONFIG_FILE" "${SSH_TARGET}:${REMOTE_DIR}/agent-tunnel.toml"
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod +x ${REMOTE_DIR}/install.sh ${REMOTE_DIR}/pi_wake_server.py && bash ${REMOTE_DIR}/install.sh --config ${REMOTE_DIR}/agent-tunnel.toml"
else
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod +x ${REMOTE_DIR}/install.sh ${REMOTE_DIR}/pi_wake_server.py && bash ${REMOTE_DIR}/install.sh"
fi
