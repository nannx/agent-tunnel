#!/usr/bin/env bash
set -Eeuo pipefail

# One-shot Tailscale setup helper for agent-tunnel.
# Requires interactive sudo once (for installing Tailscale & setting --operator=$USER)
# and browser login for `tailscale up`. Automatically configures `tailscale serve --bg 8443`,
# updates <repo>/.env with your private *.ts.net HTTPS URL, disables DEV_LOCAL_BYPASS,
# records tailscale_configured=true in .state/install-manifest.json, and restarts agent-tunnel.

SERVER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "$SERVER_DIR/../agent-tunnel.example.toml" || -d "$SERVER_DIR/../.state" ]]; then
  REPO_ROOT="$(cd "$SERVER_DIR/.." && pwd)"
else
  REPO_ROOT="$SERVER_DIR"
fi
STATE_DIR="${AGENT_TUNNEL_HOME:-$REPO_ROOT/.state}"
MANIFEST_PATH="$STATE_DIR/install-manifest.json"
ENV_FILE="$REPO_ROOT/.env"
PORT="${AGENT_TUNNEL_BIND_PORT:-8443}"
NTFY_PORT="${AGENT_TUNNEL_NTFY_PORT:-2586}"
FORCE_ENABLE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --force) FORCE_ENABLE=1; shift ;;
    -h|--help)
      echo "Usage: $0 [--force]"
      echo "  Configures direct desktop 'tailscale serve' HTTPS exposure."
      echo "  When [gateway].enabled = true, desktop runs as a pure-compute loopback worker"
      echo "  connected via outbound WorkerTunnel; pass --force only if you also want direct access."
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

log() { printf '[agent-tunnel/tailscale] %s\n' "$*"; }

CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
LOADER="${REPO_ROOT}/config/loader.py"
if [[ "$FORCE_ENABLE" -eq 0 && -f "$CONFIG_FILE" && -f "$LOADER" ]] && command -v python3 >/dev/null 2>&1; then
  _gw_enabled="$(python3 "$LOADER" --config "$CONFIG_FILE" --get gateway.enabled 2>/dev/null || true)"
  if [[ "${_gw_enabled,,}" == "true" || "$_gw_enabled" == "1" ]]; then
    echo "ERROR: [gateway].enabled = true in ${CONFIG_FILE}." >&2
    echo "In 24/7 Edge Gateway mode, desktop runs as a pure-compute loopback worker (outbound WorkerTunnel)" >&2
    echo "and does NOT need inbound Tailscale Serve exposure on desktop." >&2
    echo "Re-run with --force if you intentionally want direct desktop Tailscale Serve." >&2
    exit 1
  fi
fi

if ! command -v tailscale >/dev/null 2>&1; then
  log "Installing Tailscale via official installer (sudo password required)..."
  curl -fsSL https://tailscale.com/install.sh | sh
fi

if ! tailscale status >/dev/null 2>&1; then
  log "Authenticating this workstation on your Tailscale tailnet..."
  sudo tailscale up --operator="$USER"
else
  sudo tailscale set --operator="$USER" || true
fi

TS_DNS="$(tailscale status --json | python3 -c 'import json,sys; s=json.load(sys.stdin); print((s.get("Self",{}).get("DNSName") or "").rstrip("."))')"
if [[ -z "$TS_DNS" ]]; then
  echo "ERROR: Could not determine Tailscale MagicDNS hostname. Ensure MagicDNS & HTTPS are enabled in Tailscale admin console." >&2
  exit 1
fi

log "Configuring tailscale serve HTTPS proxy for agent-tunnel (:$PORT)..."
tailscale serve --bg "$PORT"

if systemctl --user is-active agent-tunnel-ntfy.service >/dev/null 2>&1; then
  log "Also exposing self-hosted ntfy under https://$TS_DNS/ntfy ..."
  tailscale serve --bg --set-path /ntfy "http://127.0.0.1:$NTFY_PORT" || true
fi

PUBLIC_URL="https://$TS_DNS"
CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
if [[ -f "$CONFIG_FILE" ]]; then
  log "Updating $CONFIG_FILE -> server.public_url=$PUBLIC_URL, dev_local_bypass=false"
  python3 - "$CONFIG_FILE" "$PUBLIC_URL" <<'PY'
import pathlib, re, sys
cfg_path = pathlib.Path(sys.argv[1])
pub_url = sys.argv[2]
text = cfg_path.read_text(encoding="utf-8")

def replace_in_section(src: str, section: str, key: str, raw_val: str) -> str:
    sec_pat = re.compile(rf"(?ms)(^\[{re.escape(section)}\]\s*\n)(.*?)(?=^\[|\Z)")
    m = sec_pat.search(src)
    if not m:
        return src.rstrip() + f"\n\n[{section}]\n{key} = {raw_val}\n"
    head, body = m.group(1), m.group(2)
    key_pat = re.compile(rf"(?m)^{re.escape(key)}\s*=.*$")
    if key_pat.search(body):
        new_body = key_pat.sub(f"{key} = {raw_val}", body, count=1)
    else:
        new_body = body.rstrip("\n") + f"\n{key} = {raw_val}\n"
    return src[: m.start()] + head + new_body + src[m.end() :]

text = replace_in_section(text, "server", "dev_local_bypass", "false")
text = replace_in_section(text, "server", "require_tailscale_header", "true")
text = replace_in_section(text, "server", "public_url", f'"{pub_url}"')
cfg_path.write_text(text, encoding="utf-8")
PY
else
  log "Updating $ENV_FILE -> PUBLIC_BASE_URL=$PUBLIC_URL, DEV_LOCAL_BYPASS=false"
  python3 - "$ENV_FILE" "$PUBLIC_URL" <<'PY'
import pathlib, re, sys
env_path = pathlib.Path(sys.argv[1])
pub_url = sys.argv[2]
text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""

def upsert(s: str, key: str, val: str) -> str:
    pat = re.compile(rf"(?m)^{re.escape(key)}=.*$")
    line = f"{key}={val}"
    if pat.search(s):
        return pat.sub(line, s)
    return (s.rstrip("\n") + "\n" + line + "\n").lstrip("\n")

text = upsert(text, "AGENT_TUNNEL_DEV_LOCAL_BYPASS", "false")
text = upsert(text, "AGENT_TUNNEL_REQUIRE_TAILSCALE_HEADER", "true")
text = upsert(text, "AGENT_TUNNEL_PUBLIC_BASE_URL", pub_url)
env_path.write_text(text, encoding="utf-8")
PY
fi

if [[ -f "$MANIFEST_PATH" ]]; then
  python3 - "$MANIFEST_PATH" <<'PY'
import json, sys
p = sys.argv[1]
m = json.load(open(p, encoding="utf-8"))
m["tailscale_configured"] = True
with open(p, "w", encoding="utf-8") as f:
    json.dump(m, f, indent=2)
PY
fi

log "Restarting agent-tunnel.service with Tailscale auth enforced..."
systemctl --user restart agent-tunnel.service

cat <<EOF

========================================================================
Tailscale HTTPS tunnel is LIVE!
  Android Chrome PWA URL : $PUBLIC_URL
  ntfy Android topic URL : $PUBLIC_URL/ntfy/agent-tunnel
  Uninstall cleanly      : $REPO_ROOT/uninstall.sh
========================================================================
EOF
