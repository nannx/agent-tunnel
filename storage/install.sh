#!/usr/bin/env bash
set -Eeuo pipefail

# Self-contained systemd + tailscale serve installer for `agent-tunnel-storage` (Linux Surface Book).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${HOME}/.local/share/agent-tunnel-storage"
DATA_DIR="${HOME}/.local/state/agent-tunnel-storage"
ENV_FILE="${INSTALL_DIR}/storage.env"
UNIT_DIR="${HOME}/.config/systemd/user"
UNIT_FILE="${UNIT_DIR}/agent-tunnel-storage.service"

CONFIG_FILE=""
if [[ -f "${SCRIPT_DIR}/agent-tunnel.toml" ]]; then
  CONFIG_FILE="${SCRIPT_DIR}/agent-tunnel.toml"
elif [[ -f "${SCRIPT_DIR}/../agent-tunnel.toml" ]]; then
  CONFIG_FILE="${SCRIPT_DIR}/../agent-tunnel.toml"
fi

BIND_HOST="127.0.0.1"
BIND_PORT="8788"
TS_PORT="8443"
SECRET=""
ALLOWED_ORIGINS=""
ALLOWED_LOGINS=""
MAX_UPLOAD_MB="500"
MAX_DISK_GB="100"
ORPHAN_HOURS="24"

ARGS=("$@")
for (( i=0; i<${#ARGS[@]}; i++ )); do
  if [[ "${ARGS[$i]}" == "--config" && $((i+1)) -lt ${#ARGS[@]} ]]; then
    CONFIG_FILE="${ARGS[$((i+1))]}"
  fi
done

LOADER=""
for candidate in "${SCRIPT_DIR}/config/loader.py" "${SCRIPT_DIR}/../config/loader.py"; do
  if [[ -f "$candidate" ]]; then
    LOADER="$candidate"
    break
  fi
done

if [[ -n "$CONFIG_FILE" && -f "$CONFIG_FILE" && -n "$LOADER" ]]; then
  eval "$(python3 "$LOADER" --config "$CONFIG_FILE" --component storage --format shell)"
  BIND_HOST="${STORAGE_BIND_HOST:-$BIND_HOST}"
  BIND_PORT="${STORAGE_BIND_PORT:-$BIND_PORT}"
  TS_PORT="${STORAGE_TAILSCALE_PORT:-$TS_PORT}"
  DATA_DIR="${STORAGE_DATA_DIR:-$DATA_DIR}"
  SECRET="${STORAGE_SECRET:-$SECRET}"
  ALLOWED_ORIGINS="${STORAGE_ALLOWED_ORIGINS:-$ALLOWED_ORIGINS}"
  ALLOWED_LOGINS="${STORAGE_ALLOWED_LOGINS:-$ALLOWED_LOGINS}"
  MAX_UPLOAD_MB="${STORAGE_MAX_UPLOAD_MB:-$MAX_UPLOAD_MB}"
  MAX_DISK_GB="${STORAGE_MAX_DISK_GB:-$MAX_DISK_GB}"
  ORPHAN_HOURS="${STORAGE_ORPHAN_UPLOAD_TTL_HOURS:-$ORPHAN_HOURS}"
fi

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) shift 2 ;;
    --bind-host) BIND_HOST="$2"; shift 2 ;;
    --port) BIND_PORT="$2"; shift 2 ;;
    --https-port) TS_PORT="$2"; shift 2 ;;
    --data-dir) DATA_DIR="$2"; shift 2 ;;
    --secret) SECRET="$2"; shift 2 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

DATA_DIR="${DATA_DIR/#\~/$HOME}"
mkdir -p "$INSTALL_DIR/bin" "$DATA_DIR" "$UNIT_DIR"

if [[ -x "$SCRIPT_DIR/bin/agent-tunnel-storage" ]]; then
  cp "$SCRIPT_DIR/bin/agent-tunnel-storage" "$INSTALL_DIR/bin/agent-tunnel-storage.new"
  chmod 755 "$INSTALL_DIR/bin/agent-tunnel-storage.new"
  mv -f "$INSTALL_DIR/bin/agent-tunnel-storage.new" "$INSTALL_DIR/bin/agent-tunnel-storage"
elif [[ ! -x "$INSTALL_DIR/bin/agent-tunnel-storage" ]]; then
  echo "ERROR: agent-tunnel-storage binary not found in $SCRIPT_DIR/bin/" >&2
  exit 1
fi

install -m 600 /dev/null "$ENV_FILE"
cat > "$ENV_FILE" <<EOF
STORAGE_BIND_HOST=${BIND_HOST}
STORAGE_BIND_PORT=${BIND_PORT}
STORAGE_DATA_DIR=${DATA_DIR}
STORAGE_SECRET=${SECRET}
STORAGE_ALLOWED_ORIGINS=${ALLOWED_ORIGINS}
STORAGE_ALLOWED_LOGINS=${ALLOWED_LOGINS}
STORAGE_REQUIRE_TAILSCALE_HEADER=false
STORAGE_MAX_UPLOAD_MB=${MAX_UPLOAD_MB}
STORAGE_MAX_DISK_GB=${MAX_DISK_GB}
STORAGE_ORPHAN_UPLOAD_TTL_HOURS=${ORPHAN_HOURS}
RUST_LOG=info
EOF
chmod 600 "$ENV_FILE"

cat > "$UNIT_FILE" <<EOF
[Unit]
Description=agent-tunnel — Media & File Storage Tier (Rust)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${INSTALL_DIR}/bin/agent-tunnel-storage
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

sudo -n loginctl enable-linger "$USER" 2>/dev/null || loginctl enable-linger "$USER" 2>/dev/null || true
systemctl --user daemon-reload
systemctl --user enable agent-tunnel-storage.service
systemctl --user restart agent-tunnel-storage.service

PROBE_HOST="${BIND_HOST}"
[[ "$PROBE_HOST" == "0.0.0.0" || "$PROBE_HOST" == "::" ]] && PROBE_HOST="127.0.0.1"

READY=0
for _ in $(seq 1 20); do
  if python3 -c "import socket; s=socket.create_connection(('${PROBE_HOST}', ${BIND_PORT}), 0.2); s.close()" 2>/dev/null; then
    READY=1
    break
  fi
  sleep 0.2
done
if [[ "$READY" -ne 1 ]]; then
  echo "ERROR: agent-tunnel-storage failed to listen on ${BIND_HOST}:${BIND_PORT}" >&2
  journalctl --user -u agent-tunnel-storage.service -n 30 --no-pager >&2 || true
  exit 1
fi

if command -v tailscale >/dev/null 2>&1; then
  sudo -n tailscale set --operator="$USER" 2>/dev/null || true
  tailscale serve --bg --https="${TS_PORT}" "http://${PROBE_HOST}:${BIND_PORT}" || {
    echo "WARN: 'tailscale serve' failed (run 'sudo tailscale set --operator=$USER' once)." >&2
  }
fi

echo "[agent-tunnel/storage] LIVE on http://${BIND_HOST}:${BIND_PORT} (data_dir=${DATA_DIR})"
