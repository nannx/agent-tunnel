#!/usr/bin/env bash
set -Eeuo pipefail

# Self-contained installer for the `hook/` Wake-on-LAN webhook component (runs on Raspberry Pi or any LAN host).
# Reads centralized `agent-tunnel.toml` if provided (or present alongside hook/), with CLI flags overriding.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${HOME}/.local/share/agent-tunnel-hook"
STATE_DIR="${HOME}/.local/state/agent-tunnel-hook"
ENV_FILE="${INSTALL_DIR}/hook.env"
UNIT_DIR="${HOME}/.config/systemd/user"
UNIT_FILE="${UNIT_DIR}/agent-tunnel-hook.service"
LEGACY_UNIT_FILE="${UNIT_DIR}/agent-tunnel-pi-wake.service"

CONFIG_FILE=""
if [[ -f "${SCRIPT_DIR}/agent-tunnel.toml" ]]; then
  CONFIG_FILE="${SCRIPT_DIR}/agent-tunnel.toml"
elif [[ -f "${SCRIPT_DIR}/../agent-tunnel.toml" ]]; then
  CONFIG_FILE="${SCRIPT_DIR}/../agent-tunnel.toml"
fi

MACS=""
BROADCAST="255.255.255.255"
DESKTOP_IP=""
ALLOWED_ORIGINS=""
ALLOWED_LOGINS=""
WAKE_TOKEN=""
BIND_HOST="127.0.0.1"
PORT="8787"
PATH_PREFIX="/wake"

# First pass: locate --config if passed
ARGS=("$@")
for (( i=0; i<${#ARGS[@]}; i++ )); do
  if [[ "${ARGS[$i]}" == "--config" && $((i+1)) -lt ${#ARGS[@]} ]]; then
    CONFIG_FILE="${ARGS[$((i+1))]}"
  fi
done

# Pre-populate defaults from centralized agent-tunnel.toml (zero external deps, Python 3.11+ tomllib)
if [[ -n "$CONFIG_FILE" && -f "$CONFIG_FILE" ]]; then
  eval "$(python3 - "$CONFIG_FILE" <<'PY'
import shlex, sys, tomllib
with open(sys.argv[1], "rb") as f:
    cfg = tomllib.load(f)
net = cfg.get("network") or {}
srv = cfg.get("server") or {}
hook = cfg.get("hook") or {}
cli = cfg.get("client") or {}

def csv(v):
    if isinstance(v, list):
        return ",".join(str(x).strip() for x in v if str(x).strip())
    return str(v or "").strip()

origins = []
for item in (hook.get("allowed_origins") or []):
    s = str(item).strip().rstrip("/")
    if s and s not in origins:
        origins.append(s)
for extra in (srv.get("public_url"), cli.get("public_url")):
    s = str(extra or "").strip().rstrip("/")
    if s and s not in origins:
        origins.append(s)

vals = {
    "MACS": csv(srv.get("macs")),
    "BROADCAST": csv(hook.get("broadcast_addrs")) or "255.255.255.255",
    "DESKTOP_IP": str(srv.get("lan_ip") or "").strip(),
    "ALLOWED_ORIGINS": ",".join(origins),
    "ALLOWED_LOGINS": str(net.get("tailnet_login") or "").strip(),
    "WAKE_TOKEN": str(hook.get("wake_token") or "").strip(),
    "BIND_HOST": str(hook.get("bind_host") or "127.0.0.1").strip(),
    "PORT": str(hook.get("bind_port") or 8787),
    "PATH_PREFIX": str(hook.get("tailscale_path") or "/wake").strip(),
}
for k, v in vals.items():
    print(f"{k}={shlex.quote(v)}")
PY
)"
fi

# Second pass: CLI flags override config values
while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) shift 2 ;;
    --macs) MACS="$2"; shift 2 ;;
    --broadcast) BROADCAST="$2"; shift 2 ;;
    --desktop-ip) DESKTOP_IP="$2"; shift 2 ;;
    --origin) ALLOWED_ORIGINS="$2"; shift 2 ;;
    --login) ALLOWED_LOGINS="$2"; shift 2 ;;
    --token) WAKE_TOKEN="$2"; shift 2 ;;
    --bind-host) BIND_HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --path) PATH_PREFIX="$2"; shift 2 ;;
    -h|--help)
      echo "Usage: $0 [--config agent-tunnel.toml] [--macs MAC1,MAC2] [--origin URL] [--login email] [--broadcast IP] [--desktop-ip IP] [--token SECRET] [--port 8787]"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$MACS" ]]; then
  echo "ERROR: Desktop MACs required (via agent-tunnel.toml [server].macs or --macs)" >&2
  exit 2
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "ERROR: python3 is required." >&2
  exit 1
fi

mkdir -p "$INSTALL_DIR" "$STATE_DIR" "$UNIT_DIR"
cp "$SCRIPT_DIR/pi_wake_server.py" "$INSTALL_DIR/pi_wake_server.py"
chmod +x "$INSTALL_DIR/pi_wake_server.py"

cat > "$ENV_FILE" <<EOF
WAKE_BIND_HOST=${BIND_HOST}
WAKE_BIND_PORT=${PORT}
WAKE_DESKTOP_MACS=${MACS}
WAKE_BROADCAST_ADDRS=${BROADCAST}
WAKE_DESKTOP_IP=${DESKTOP_IP}
WAKE_ALLOWED_ORIGINS=${ALLOWED_ORIGINS}
WAKE_ALLOWED_LOGINS=${ALLOWED_LOGINS}
WAKE_REQUIRE_TAILSCALE_HEADER=true
WAKE_TOKEN=${WAKE_TOKEN}
WAKE_STATE_FILE=${STATE_DIR}/state.json
EOF
chmod 600 "$ENV_FILE"

# Cleanly retire legacy pre-reorg unit if present so port 8787 never conflicts
if [[ -f "$LEGACY_UNIT_FILE" ]]; then
  systemctl --user disable --now agent-tunnel-pi-wake.service >/dev/null 2>&1 || true
  rm -f "$LEGACY_UNIT_FILE"
fi

cat > "$UNIT_FILE" <<EOF
[Unit]
Description=agent-tunnel — Wake-on-LAN Hook Service
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
EnvironmentFile=${ENV_FILE}
ExecStart=/usr/bin/python3 ${INSTALL_DIR}/pi_wake_server.py
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

# Keep user systemd service running across reboots without interactive login
sudo -n loginctl enable-linger "$USER" 2>/dev/null || loginctl enable-linger "$USER" 2>/dev/null || true

systemctl --user daemon-reload
systemctl --user enable agent-tunnel-hook.service
systemctl --user restart agent-tunnel-hook.service

# Wait briefly for listener readiness (prevents transient 502 right after restart)
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if python3 -c "import socket; s=socket.create_connection(('${BIND_HOST}', ${PORT}), 0.2); s.close()" 2>/dev/null; then
    break
  fi
  sleep 0.2
done

if command -v tailscale >/dev/null 2>&1; then
  sudo -n tailscale set --operator="$USER" 2>/dev/null || true
  tailscale serve --bg --set-path "${PATH_PREFIX}" "http://${BIND_HOST}:${PORT}" || {
    echo "WARN: 'tailscale serve' failed (run 'sudo tailscale set --operator=$USER' once)." >&2
  }
  TS_DNS="$(tailscale status --json | python3 -c 'import json,sys; print((json.load(sys.stdin).get("Self",{}).get("DNSName") or "").rstrip("."))' 2>/dev/null || true)"
else
  TS_DNS="<your-hook-host>.ts.net"
fi

WAKE_URL="https://${TS_DNS}${PATH_PREFIX}"
cat <<EOF

========================================================================
agent-tunnel Hook Component is LIVE!
  Service : systemctl --user status agent-tunnel-hook.service
  URL     : ${WAKE_URL}
  Health  : curl -fsS ${WAKE_URL}/health
  Wake    : curl -fsS -X POST ${WAKE_URL}
========================================================================
EOF
