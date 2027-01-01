#!/usr/bin/env bash
set -Eeuo pipefail

# Standalone build & deploy script for the `client/` PWA component.
# Reads centralized `agent-tunnel.toml` to emit `public/runtime-config.json` (connecting client -> server & gateway),
# builds `client/dist/`, and optionally deploys to a remote static host (`--target user@host:/path`).
#
# Usage:
#   ./client/deploy.sh [--config agent-tunnel.toml] [--skip-install] [--target user@host:/var/www/agent-tunnel]

CLIENT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$CLIENT_DIR/../agent-tunnel.example.toml" ]]; then
  REPO_ROOT="$(cd "$CLIENT_DIR/.." && pwd)"
else
  REPO_ROOT="$CLIENT_DIR"
fi

CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
DEPLOY_TARGET=""
SKIP_INSTALL=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG_FILE="$2"; shift 2 ;;
    --target) DEPLOY_TARGET="$2"; shift 2 ;;
    --skip-install) SKIP_INSTALL=1; shift ;;
    -h|--help)
      sed -n '3,9p' "$0"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

log() { printf '[agent-tunnel/client] %s\n' "$*"; }

# Generate runtime-config.json from centralized agent-tunnel.toml via config/loader.py
RUNTIME_CFG="$CLIENT_DIR/public/runtime-config.json"
LOADER="$REPO_ROOT/config/loader.py"
if [[ -f "$CONFIG_FILE" && -f "$LOADER" ]] && command -v python3 >/dev/null 2>&1; then
  log "Generating runtime-config.json from ${CONFIG_FILE} ..."
  python3 "$LOADER" --config "$CONFIG_FILE" --component client --format json > "$RUNTIME_CFG"
  if [[ -z "$DEPLOY_TARGET" ]]; then
    DEPLOY_TARGET="$(python3 "$LOADER" --config "$CONFIG_FILE" --get client.deploy_target || true)"
  fi
fi

if [[ "$SKIP_INSTALL" -eq 0 ]]; then
  if [[ -f "$CLIENT_DIR/package-lock.json" ]]; then
    npm --prefix "$CLIENT_DIR" ci --no-audit --no-fund
  else
    npm --prefix "$CLIENT_DIR" install --no-audit --no-fund
  fi
fi

log "Building React + Vite PWA bundle in ${CLIENT_DIR}/dist ..."
npm --prefix "$CLIENT_DIR" run build

if [[ -n "$DEPLOY_TARGET" ]]; then
  log "Deploying client/dist/ to ${DEPLOY_TARGET} ..."
  if command -v rsync >/dev/null 2>&1; then
    rsync -avz --delete "$CLIENT_DIR/dist/" "${DEPLOY_TARGET%/}/"
  else
    scp -r "$CLIENT_DIR/dist/"* "${DEPLOY_TARGET%/}/"
  fi
fi

log "Client build & deploy complete (${CLIENT_DIR}/dist)."
