#!/usr/bin/env bash
set -Eeuo pipefail

# Self-contained installer for the `gateway/` 24/7 Edge Staging Gateway (Raspberry Pi / always-on LAN host).
# Reads centralized `agent-tunnel.toml` (`[gateway]` with legacy `[hook]` fallback), with CLI flags overriding.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_DIR="${HOME}/.local/share/agent-tunnel-gateway"
STATE_DIR="${HOME}/.local/state/agent-tunnel-gateway"
ENV_FILE="${INSTALL_DIR}/gateway.env"
UNIT_DIR="${HOME}/.config/systemd/user"
UNIT_FILE="${UNIT_DIR}/agent-tunnel-gateway.service"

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
GATEWAY_TOKEN=""
BIND_HOST="127.0.0.1"
PORT="8787"
TS_PORT="443"
GATEWAY_WAKE_ON_APP_OPEN="false"
GATEWAY_UPSTREAM_URL=""
GATEWAY_PUBLIC_URL=""
GATEWAY_NTFY_BASE_URL=""
REINSTALL_DEPS=0
NTFY_MODE="auto"

# First pass: locate --config if passed
ARGS=("$@")
for (( i=0; i<${#ARGS[@]}; i++ )); do
  if [[ "${ARGS[$i]}" == "--config" && $((i+1)) -lt ${#ARGS[@]} ]]; then
    CONFIG_FILE="${ARGS[$((i+1))]}"
  fi
done

# Pre-populate defaults from centralized agent-tunnel.toml (Python 3.11+ stdlib tomllib)
if [[ -n "$CONFIG_FILE" && -f "$CONFIG_FILE" ]]; then
  eval "$(python3 - "$CONFIG_FILE" <<'PY'
import shlex, sys, tomllib
from urllib.parse import urlparse
with open(sys.argv[1], "rb") as f:
    cfg = tomllib.load(f)
net = cfg.get("network") or {}
srv = cfg.get("server") or {}
gw = dict(cfg.get("hook") or {})
if isinstance(cfg.get("gateway"), dict):
    gw.update(cfg["gateway"])
cli = cfg.get("client") or {}

def csv(v):
    if isinstance(v, list):
        return ",".join(str(x).strip() for x in v if str(x).strip())
    return str(v or "").strip()

def bstr(v):
    return "true" if v in (True, 1, "1", "true", "True", "yes", "on") else "false"

origins = []
for item in (gw.get("allowed_origins") or []):
    s = str(item).strip().rstrip("/")
    if s and s not in origins:
        origins.append(s)
for extra in (srv.get("public_url"), cli.get("public_url")):
    s = str(extra or "").strip().rstrip("/")
    if s and s not in origins:
        origins.append(s)

gw_url = str(gw.get("gateway_url") or gw.get("public_url") or "").strip().rstrip("/")
if gw_url.endswith("/wake"):
    gw_url = gw_url[:-len("/wake")].rstrip("/")

ts_port = gw.get("tailscale_port")
if not ts_port and gw_url:
    try:
        ts_port = urlparse(gw_url).port
    except ValueError:
        ts_port = None
ts_port = str(ts_port or 443)

token = str(gw.get("token") or gw.get("wake_token") or "").strip()

vals = {
    "MACS": csv(srv.get("macs")),
    "BROADCAST": csv(gw.get("broadcast_addrs")) or "255.255.255.255",
    "DESKTOP_IP": str(srv.get("lan_ip") or "").strip(),
    "ALLOWED_ORIGINS": ",".join(origins),
    "ALLOWED_LOGINS": str(net.get("tailnet_login") or "").strip(),
    "GATEWAY_TOKEN": token,
    "BIND_HOST": str(gw.get("bind_host") or "127.0.0.1").strip(),
    "PORT": str(gw.get("bind_port") or 8787),
    "TS_PORT": ts_port,
    "GATEWAY_WAKE_ON_APP_OPEN": bstr(gw.get("wake_on_app_open", False)),
    "GATEWAY_UPSTREAM_URL": str(gw.get("upstream_url") or srv.get("public_url") or "").strip().rstrip("/"),
    "GATEWAY_PUBLIC_URL": gw_url,
    "GATEWAY_NTFY_BASE_URL": str(gw.get("ntfy_base_url") or "").strip(),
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
    --token|--gateway-token) GATEWAY_TOKEN="$2"; shift 2 ;;
    --bind-host) BIND_HOST="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --https-port) TS_PORT="$2"; shift 2 ;;
    --reinstall-deps) REINSTALL_DEPS=1; shift ;;
    --with-ntfy) NTFY_MODE="yes"; shift ;;
    --no-ntfy) NTFY_MODE="no"; shift ;;
    -h|--help)
      echo "Usage: $0 [--config agent-tunnel.toml] [--macs MAC1,MAC2] [--origin URL] [--login email] [--broadcast IP] [--desktop-ip IP] [--token SECRET] [--port 8787] [--https-port 443] [--with-ntfy|--no-ntfy] [--reinstall-deps]"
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

rm -rf "$INSTALL_DIR/gateway"
mkdir -p "$INSTALL_DIR/gateway"
if [[ -d "$SCRIPT_DIR/gateway" ]]; then
  cp -r "$SCRIPT_DIR/gateway/." "$INSTALL_DIR/gateway/"
elif [[ -f "$SCRIPT_DIR/app.py" ]]; then
  cp -r "$SCRIPT_DIR/." "$INSTALL_DIR/gateway/"
else
  echo "ERROR: gateway/ package directory not found next to install.sh" >&2
  exit 1
fi
[[ -f "$SCRIPT_DIR/pyproject.toml" ]] && cp "$SCRIPT_DIR/pyproject.toml" "$INSTALL_DIR/pyproject.toml"

if [[ -d "$SCRIPT_DIR/../client/dist" ]]; then
  rm -rf "$INSTALL_DIR/client-dist"
  mkdir -p "$INSTALL_DIR/client-dist"
  cp -r "$SCRIPT_DIR/../client/dist/." "$INSTALL_DIR/client-dist/"
elif [[ -d "$SCRIPT_DIR/client-dist" ]]; then
  rm -rf "$INSTALL_DIR/client-dist"
  mkdir -p "$INSTALL_DIR/client-dist"
  cp -r "$SCRIPT_DIR/client-dist/." "$INSTALL_DIR/client-dist/"
fi

if [[ ! -x "$INSTALL_DIR/.venv/bin/python" || "$REINSTALL_DEPS" -eq 1 ]]; then
  python3 -m venv "$INSTALL_DIR/.venv"
  "$INSTALL_DIR/.venv/bin/pip" install --upgrade pip
  "$INSTALL_DIR/.venv/bin/pip" install "fastapi>=0.115.0" "uvicorn[standard]>=0.32.0" "aiosqlite>=0.20.0" "httpx>=0.27.0" "websockets>=13.0"
fi

cat > "$ENV_FILE" <<EOF
GATEWAY_ENABLED=true
GATEWAY_BIND_HOST=${BIND_HOST}
GATEWAY_BIND_PORT=${PORT}
GATEWAY_DESKTOP_MACS=${MACS}
GATEWAY_BROADCAST_ADDRS=${BROADCAST}
GATEWAY_DESKTOP_IP=${DESKTOP_IP}
GATEWAY_ALLOWED_ORIGINS=${ALLOWED_ORIGINS}
GATEWAY_ALLOWED_LOGINS=${ALLOWED_LOGINS}
GATEWAY_REQUIRE_TAILSCALE_HEADER=true
GATEWAY_TOKEN=${GATEWAY_TOKEN}
GATEWAY_WAKE_ON_APP_OPEN=${GATEWAY_WAKE_ON_APP_OPEN}
GATEWAY_UPSTREAM_URL=${GATEWAY_UPSTREAM_URL}
GATEWAY_PUBLIC_URL=${GATEWAY_PUBLIC_URL}
GATEWAY_NTFY_BASE_URL=${GATEWAY_NTFY_BASE_URL}
GATEWAY_STATE_DIR=${STATE_DIR}
GATEWAY_CLIENT_DIST_DIR=${INSTALL_DIR}/client-dist
EOF
chmod 600 "$ENV_FILE"

# Cleanly retire legacy hook / pre-reorg units so port 8787 never conflicts
for old_unit in agent-tunnel-pi-wake.service agent-tunnel-hook.service; do
  if [[ -f "${UNIT_DIR}/${old_unit}" ]]; then
    systemctl --user disable --now "${old_unit}" >/dev/null 2>&1 || true
    rm -f "${UNIT_DIR}/${old_unit}"
  fi
done

cat > "$UNIT_FILE" <<EOF
[Unit]
Description=agent-tunnel — 24/7 Edge Staging Gateway
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=${INSTALL_DIR}
Environment=PYTHONPATH=${INSTALL_DIR}
EnvironmentFile=${ENV_FILE}
ExecStart=${INSTALL_DIR}/.venv/bin/python -m gateway
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF

# Optional 24/7 companion ntfy push bridge on the gateway host.
# Auto-installs ntfy when --with-ntfy is passed OR GATEWAY_NTFY_BASE_URL targets /ntfy on this gateway host.
SHOULD_INSTALL_NTFY=0
if [[ "$NTFY_MODE" == "yes" ]]; then
  SHOULD_INSTALL_NTFY=1
elif [[ "$NTFY_MODE" == "auto" && -n "$GATEWAY_NTFY_BASE_URL" ]]; then
  _ntfy_trimmed="${GATEWAY_NTFY_BASE_URL%/}"
  if [[ -n "$GATEWAY_PUBLIC_URL" && "$_ntfy_trimmed" == "${GATEWAY_PUBLIC_URL%/}/ntfy" ]]; then
    SHOULD_INSTALL_NTFY=1
  elif [[ "$_ntfy_trimmed" == http://127.0.0.1:2586* || "$_ntfy_trimmed" == */ntfy ]]; then
    SHOULD_INSTALL_NTFY=1
  fi
fi

NTFY_BIN=""
if [[ "$NTFY_MODE" != "no" ]]; then
  if [[ -x "${INSTALL_DIR}/bin/ntfy" ]]; then
    NTFY_BIN="${INSTALL_DIR}/bin/ntfy"
  elif command -v ntfy >/dev/null 2>&1; then
    NTFY_BIN="$(command -v ntfy)"
  elif [[ "$SHOULD_INSTALL_NTFY" -eq 1 ]]; then
    echo "[agent-tunnel/gateway] Installing companion ntfy binary into ${INSTALL_DIR}/bin/ntfy ..."
    _arch="$(uname -m)"
    case "$_arch" in
      aarch64|arm64) _ntfy_arch="linux_arm64" ;;
      x86_64|amd64)  _ntfy_arch="linux_amd64" ;;
      armv7l|armv7*) _ntfy_arch="linux_armv7" ;;
      *)             _ntfy_arch="" ;;
    esac
    if [[ -n "$_ntfy_arch" ]]; then
      if python3 - "${INSTALL_DIR}/bin" "$_ntfy_arch" <<'PY'
import json, os, shutil, stat, sys, tarfile, tempfile, urllib.request
from pathlib import Path

bin_dir = Path(sys.argv[1])
arch_tag = sys.argv[2]
req = urllib.request.Request(
    "https://api.github.com/repos/binwiederhier/ntfy/releases/latest",
    headers={"User-Agent": "agent-tunnel-gateway-installer"},
)
with urllib.request.urlopen(req, timeout=20) as resp:
    rel = json.loads(resp.read().decode("utf-8"))

asset_url = None
for asset in rel.get("assets") or []:
    name = str(asset.get("name") or "")
    if name.endswith(f"_{arch_tag}.tar.gz"):
        asset_url = asset.get("browser_download_url")
        break
if not asset_url:
    raise RuntimeError(f"No ntfy release tarball found for {arch_tag}")

bin_dir.mkdir(parents=True, exist_ok=True)
with tempfile.TemporaryDirectory() as td:
    tgz = Path(td) / "ntfy.tar.gz"
    urllib.request.urlretrieve(asset_url, tgz)
    with tarfile.open(tgz, "r:gz") as tf:
        member = next((m for m in tf.getmembers() if m.isfile() and os.path.basename(m.name) == "ntfy"), None)
        if member is None:
            raise RuntimeError("ntfy binary not found in release tarball")
        tmp_out = bin_dir / "ntfy.tmp"
        with tf.extractfile(member) as src, tmp_out.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        tmp_out.chmod(tmp_out.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        tmp_out.replace(bin_dir / "ntfy")
PY
      then
        NTFY_BIN="${INSTALL_DIR}/bin/ntfy"
      else
        echo "WARN: Automatic ntfy download failed; continuing gateway install without companion ntfy." >&2
      fi
    else
      echo "WARN: Unsupported architecture '${_arch}' for automatic ntfy download." >&2
    fi
  fi
fi

NTFY_UNIT_FILE="${UNIT_DIR}/agent-tunnel-ntfy.service"
if [[ -n "$NTFY_BIN" ]]; then
  cat > "$NTFY_UNIT_FILE" <<EOF
[Unit]
Description=agent-tunnel — 24/7 Gateway Self-Hosted ntfy Push Bridge (Loopback)
After=network-online.target
StartLimitIntervalSec=0

[Service]
Type=simple
WorkingDirectory=${STATE_DIR}
ExecStart=${NTFY_BIN} serve --listen-http 127.0.0.1:2586 --cache-file ${STATE_DIR}/ntfy-cache.db --behind-proxy
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
EOF
fi

# Keep user systemd service running across reboots without interactive login
sudo -n loginctl enable-linger "$USER" 2>/dev/null || loginctl enable-linger "$USER" 2>/dev/null || true

systemctl --user daemon-reload
if [[ -n "$NTFY_BIN" ]]; then
  systemctl --user enable agent-tunnel-ntfy.service
  systemctl --user restart agent-tunnel-ntfy.service
fi
systemctl --user enable agent-tunnel-gateway.service
systemctl --user restart agent-tunnel-gateway.service

# Wait briefly for listener readiness (prevents transient 502 right after restart)
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if python3 -c "import socket; s=socket.create_connection(('${BIND_HOST}', ${PORT}), 0.2); s.close()" 2>/dev/null; then
    break
  fi
  sleep 0.2
done

if command -v tailscale >/dev/null 2>&1; then
  sudo -n tailscale set --operator="$USER" 2>/dev/null || true
  tailscale serve --https="${TS_PORT}" --set-path /wake off >/dev/null 2>&1 || true
  tailscale serve --bg --https="${TS_PORT}" "http://${BIND_HOST}:${PORT}" || {
    echo "WARN: 'tailscale serve' failed (run 'sudo tailscale set --operator=$USER' once)." >&2
  }
  if [[ -n "$NTFY_BIN" ]]; then
    tailscale serve --bg --https="${TS_PORT}" --set-path /ntfy "http://127.0.0.1:2586" || {
      echo "WARN: 'tailscale serve --set-path /ntfy' failed." >&2
    }
  fi
  TS_DNS="$(tailscale status --json | python3 -c 'import json,sys; print((json.load(sys.stdin).get("Self",{}).get("DNSName") or "").rstrip("."))' 2>/dev/null || true)"
else
  TS_DNS="<your-gateway-host>.ts.net"
fi

if [[ "${TS_PORT}" == "443" ]]; then
  GW_URL="https://${TS_DNS}"
else
  GW_URL="https://${TS_DNS}:${TS_PORT}"
fi

cat <<EOF

========================================================================
agent-tunnel 24/7 Edge Staging Gateway is LIVE!
  Service : systemctl --user status agent-tunnel-gateway.service
  URL     : ${GW_URL}
  Health  : curl -fsS ${GW_URL}/api/v1/health
  Wake    : curl -fsS -X POST ${GW_URL}/wake
========================================================================
EOF
