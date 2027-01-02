#!/usr/bin/env bash
set -Eeuo pipefail

# One-shot, idempotent, reversible OS setup on the Linux desktop for:
#   1. Instant-warm llama-server across S3 sleep via 56 GiB RAM tmpfs (/run/nvidia-vram)
#      + NVreg_TemporaryFilePath=/run/nvidia-vram (eliminates multi-minute SSD dumps & wear)
#   2. Wake-on-WLAN (magic-packet) on active Wi-Fi + automatic Wake-on-LAN (wol g) on Ethernet
#   3. Scoped Polkit rule allowing agent-tunnel user service to call systemd-logind Suspend
#   4. Scoped udev rule allowing agent-tunnel to arm /sys/class/rtc/rtc0/wakealarm
#   5. Optional .env wiring for AGENT_TUNNEL_POWER_AUTO_SLEEP_ENABLED & WAKE_SERVICE_URL
#
# Usage:
#   sudo ./server/scripts/enable_sleep_wake.sh \
#     --wake-url "https://raspberrypi.your-tailnet.ts.net:8443" \
#     --idle-timeout 1800
#
# Revert cleanly:
#   sudo ./scripts/enable_sleep_wake.sh --revert

SERVER_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [[ -f "$SERVER_DIR/../agent-tunnel.example.toml" || -d "$SERVER_DIR/../.state" ]]; then
  REPO_ROOT="$(cd "$SERVER_DIR/.." && pwd)"
else
  REPO_ROOT="$SERVER_DIR"
fi
CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-${REPO_ROOT}/agent-tunnel.toml}"
ENV_FILE="${REPO_ROOT}/.env"
TARGET_USER="${SUDO_USER:-$USER}"
TMPFS_PATH="/run/nvidia-vram"
TMPFS_SIZE="56G"
IDLE_TIMEOUT="1800"
WAKE_URL=""
WAKE_TOKEN=""
REVERT="false"
SKIP_INITRAMFS="false"

# Pre-populate defaults from centralized agent-tunnel.toml via config/loader.py if present
LOADER="${REPO_ROOT}/config/loader.py"
if [[ -f "$CONFIG_FILE" && -f "$LOADER" ]] && command -v python3 >/dev/null 2>&1; then
  _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get server.power.vram_tmpfs_path || true)"; [[ -n "$_v" ]] && TMPFS_PATH="$_v"
  _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get server.power.vram_tmpfs_size || true)"; [[ -n "$_v" ]] && TMPFS_SIZE="$_v"
  _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get server.power.idle_timeout_sec || true)"; [[ -n "$_v" ]] && IDLE_TIMEOUT="$_v"
  _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get gateway.public_url || true)"
  [[ -z "$_v" ]] && _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get gateway.gateway_url || true)"
  [[ -z "$_v" ]] && _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get hook.public_url || true)"
  [[ -n "$_v" ]] && WAKE_URL="$_v"
  _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get gateway.token || true)"
  [[ -z "$_v" ]] && _v="$(python3 "$LOADER" --config "$CONFIG_FILE" --get hook.wake_token || true)"
  [[ -n "$_v" ]] && WAKE_TOKEN="$_v"
fi

LEGACY_MODPROBE_FILE="/etc/modprobe.d/99-agent-tunnel-nvidia-vram.conf"
MODPROBE_FILE="/etc/modprobe.d/zz-agent-tunnel-nvidia-vram.conf"
POLKIT_FILE="/etc/polkit-1/rules.d/50-agent-tunnel-suspend.rules"
RTC_UDEV_FILE="/etc/udev/rules.d/99-agent-tunnel-rtc.rules"
WOL_UDEV_FILE="/etc/udev/rules.d/99-agent-tunnel-wol.rules"
WOL_HELPER_BIN="/usr/local/sbin/agent-tunnel-enable-wol"
WOL_SERVICE_FILE="/etc/systemd/system/agent-tunnel-wol.service"
WOL_SLEEP_HOOK="/usr/lib/systemd/system-sleep/agent-tunnel-wol"
STRATA_PRESLEEP_BIN="/usr/local/sbin/agent-tunnel-strata-presleep"
STRATA_PRESLEEP_SERVICE="/etc/systemd/system/agent-tunnel-strata-presleep.service"
NM_POWERSAVE_FILE="/etc/NetworkManager/conf.d/99-agent-tunnel-wifi-powersave.conf"
FSTAB_TAG="# agent-tunnel-nvidia-vram"

log() { printf '[agent-tunnel/sleep-wake] %s\n' "$*"; }

while [[ $# -gt 0 ]]; do
  case "$1" in
    --user) TARGET_USER="$2"; shift 2 ;;
    --vram-tmpfs-size) TMPFS_SIZE="$2"; shift 2 ;;
    --idle-timeout) IDLE_TIMEOUT="$2"; shift 2 ;;
    --wake-url) WAKE_URL="$2"; shift 2 ;;
    --wake-token) WAKE_TOKEN="$2"; shift 2 ;;
    --skip-initramfs) SKIP_INITRAMFS="true"; shift ;;
    --revert) REVERT="true"; shift ;;
    -h|--help)
      sed -n '3,20p' "$0"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ "${EUID}" -ne 0 ]]; then
  echo "ERROR: Please run with sudo: sudo $0 $*" >&2
  exit 1
fi

if [[ "$REVERT" == "true" ]]; then
  log "Reverting agent-tunnel sleep/wake host configuration..."
  systemctl disable --now agent-tunnel-wol.service 2>/dev/null || true
  systemctl disable agent-tunnel-strata-presleep.service 2>/dev/null || true
  rm -f "$LEGACY_MODPROBE_FILE" "$MODPROBE_FILE" "$POLKIT_FILE" "$RTC_UDEV_FILE" \
    "$WOL_UDEV_FILE" "$WOL_HELPER_BIN" "$WOL_SERVICE_FILE" "$WOL_SLEEP_HOOK" \
    "$STRATA_PRESLEEP_BIN" "$STRATA_PRESLEEP_SERVICE" "$NM_POWERSAVE_FILE"
  systemctl daemon-reload 2>/dev/null || true
  if grep -q "$FSTAB_TAG" /etc/fstab 2>/dev/null; then
    grep -v "$FSTAB_TAG" /etc/fstab > /etc/fstab.agent-tunnel.tmp
    mv /etc/fstab.agent-tunnel.tmp /etc/fstab
  fi
  if mountpoint -q "$TMPFS_PATH" 2>/dev/null; then
    umount "$TMPFS_PATH" || true
  fi
  # 4b. Pre-sleep Strata unload unit (strictly Before=nvidia-suspend.service so KDE/manual sleep is also OOM-safe)
log "4b/5 Installing Strata pre-sleep unload unit (Before=nvidia-suspend.service)..."
cat > "$STRATA_PRESLEEP_BIN" <<EOF
#!/usr/bin/env python3
"""Unload Strata GPU VRAM + host RAM expert store before nvidia-suspend.service snapshots VRAM.

Fast no-op (<20ms) when Strata is not running, already in standby (loaded=false),
when backend is llama.cpp, or when server.power.strata_unload_on_sleep = false.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tomllib
import urllib.error
import urllib.request

CFG_PATH = Path("${CONFIG_FILE}")
BASE_URL = "http://127.0.0.1:8090"
API_KEY = ""
WAIT_SEC = 20

if CFG_PATH.is_file():
    try:
        cfg = tomllib.loads(CFG_PATH.read_text(encoding="utf-8"))
        pwr = cfg.get("server", {}).get("power", {})
        if isinstance(pwr, dict):
            if pwr.get("strata_unload_on_sleep") is False:
                sys.exit(0)
            if pwr.get("strata_unload_wait_sec") is not None:
                WAIT_SEC = max(1, int(round(float(pwr["strata_unload_wait_sec"]))))
        llm = cfg.get("llm", {})
        if isinstance(llm, dict):
            raw = str(llm.get("base_url") or "").strip().rstrip("/")
            if raw:
                BASE_URL = raw[:-3].rstrip("/") if raw.endswith("/v1") else raw
            API_KEY = str(llm.get("api_key") or "").strip()
    except Exception:
        pass

headers = {"Content-Type": "application/json"}
if API_KEY:
    headers["Authorization"] = f"Bearer {API_KEY}"

try:
    req = urllib.request.Request(f"{BASE_URL}/health", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=2.0) as resp:
        health = json.loads(resp.read().decode("utf-8", errors="ignore"))
except Exception:
    sys.exit(0)

if not isinstance(health, dict) or health.get("service") != "strata" or health.get("loaded") is not True:
    sys.exit(0)

print(f"[agent-tunnel-strata-presleep] Unloading Strata at {BASE_URL} (wait={WAIT_SEC}s)...", flush=True)
try:
    req = urllib.request.Request(
        f"{BASE_URL}/unload?wait={WAIT_SEC}",
        data=b"{}",
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=WAIT_SEC + 10.0) as resp:
        body = resp.read().decode("utf-8", errors="ignore").strip()
        print(f"[agent-tunnel-strata-presleep] HTTP {resp.status}: {body}", flush=True)
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="ignore").strip()
    print(f"[agent-tunnel-strata-presleep] HTTP {exc.code}: {body}", file=sys.stderr, flush=True)
except Exception as exc:
    print(f"[agent-tunnel-strata-presleep] Failed: {exc}", file=sys.stderr, flush=True)
EOF
chmod 0755 "$STRATA_PRESLEEP_BIN"

cat > "$STRATA_PRESLEEP_SERVICE" <<EOF
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
[Unit]
Description=agent-tunnel — Unload Strata GPU/RAM Store before NVIDIA Suspend
Before=nvidia-suspend.service systemd-suspend.service systemd-hibernate.service systemd-suspend-then-hibernate.service systemd-hybrid-sleep.service

[Service]
Type=oneshot
ExecStart=${STRATA_PRESLEEP_BIN}
TimeoutStartSec=35

[Install]
WantedBy=systemd-suspend.service systemd-hibernate.service systemd-suspend-then-hibernate.service systemd-hybrid-sleep.service
EOF

systemctl daemon-reload 2>/dev/null || true
systemctl enable agent-tunnel-strata-presleep.service 2>/dev/null || true

udevadm control --reload-rules 2>/dev/null || true
  if [[ "$SKIP_INITRAMFS" != "true" ]] && command -v update-initramfs >/dev/null 2>&1; then
    update-initramfs -u || true
  fi
  log "Reverted OS files cleanly. Reboot once to restore default NVIDIA TemporaryFilePath."
  exit 0
fi

# 1. RAM-backed tmpfs for NVIDIA PreserveVideoMemoryAllocations
log "1/5 Configuring ${TMPFS_SIZE} RAM tmpfs at ${TMPFS_PATH} for instant-warm NVIDIA VRAM..."
mkdir -p "$TMPFS_PATH"
chmod 1777 "$TMPFS_PATH"

FSTAB_LINE="tmpfs ${TMPFS_PATH} tmpfs defaults,noatime,mode=1777,size=${TMPFS_SIZE} 0 0 ${FSTAB_TAG}"
if grep -q "$FSTAB_TAG" /etc/fstab 2>/dev/null; then
  grep -v "$FSTAB_TAG" /etc/fstab > /etc/fstab.agent-tunnel.tmp
  printf '%s\n' "$FSTAB_LINE" >> /etc/fstab.agent-tunnel.tmp
  mv /etc/fstab.agent-tunnel.tmp /etc/fstab
else
  printf '\n%s\n' "$FSTAB_LINE" >> /etc/fstab
fi

if mountpoint -q "$TMPFS_PATH" 2>/dev/null; then
  mount -o "remount,size=${TMPFS_SIZE},mode=1777" "$TMPFS_PATH"
else
  mount "$TMPFS_PATH"
fi

# Remove legacy 99- prefix (sorts before nvidia-graphics-drivers-kms.conf in ASCII)
rm -f "$LEGACY_MODPROBE_FILE"

cat > "$MODPROBE_FILE" <<EOF
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
# Keeps llama-server VRAM warm in RAM across S3 suspend (~3-6s, zero SSD wear)
# Prefixed with zz- so it sorts AFTER Ubuntu's nvidia-graphics-drivers-kms.conf
options nvidia NVreg_PreserveVideoMemoryAllocations=1
options nvidia NVreg_TemporaryFilePath=${TMPFS_PATH}
EOF

WINNING_NV_PATH="$(modprobe -c 2>/dev/null | awk '/^options nvidia / && /NVreg_TemporaryFilePath=/ {for(i=1;i<=NF;i++) if($i ~ /^NVreg_TemporaryFilePath=/) val=$i} END{sub(/^NVreg_TemporaryFilePath=/, "", val); print val}')"
if [[ "$WINNING_NV_PATH" != "$TMPFS_PATH" ]]; then
  log "WARNING: modprobe -c reports winning NVreg_TemporaryFilePath='${WINNING_NV_PATH}' (expected '${TMPFS_PATH}'). Check /etc/modprobe.d/ ordering!"
else
  log "  Verified modprobe -c winning NVreg_TemporaryFilePath=${WINNING_NV_PATH}"
fi

# 2. Enable WoWLAN (magic-packet = 0x8) on Wi-Fi, PCIe wakeup chain, & Ethernet WoL
log "2/5 Enabling WoWLAN (magic-packet), PCIe wakeup path, Wi-Fi powersave=off, & Ethernet WoL..."

# Install reusable boot/pre-sleep/post-resume helper that persists volatile iw + sysfs wakeup flags
cat > "$WOL_HELPER_BIN" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

# 1. Enable WoWLAN magic-packet on all Wi-Fi PHYs
if command -v iw >/dev/null 2>&1; then
  for phy in /sys/class/ieee80211/phy*; do
    [[ -d "$phy" ]] || continue
    phy_name="$(basename "$phy")"
    iw phy "$phy_name" wowlan enable magic-packet 2>/dev/null || true
  done
fi

# 2. Enable Ethernet WoL (magic packet) and PCIe wakeup chain for all Wi-Fi + Ethernet NICs
for netdev in /sys/class/net/*; do
  [[ -e "$netdev" ]] || continue
  iface="$(basename "$netdev")"
  case "$iface" in
    en*|eth*)
      if command -v ethtool >/dev/null 2>&1; then
        ethtool -s "$iface" wol g 2>/dev/null || true
      fi
      ;;
    wl*)
      ;;
    *)
      continue
      ;;
  esac

  dev_path="$(readlink -f "$netdev/device" 2>/dev/null || true)"
  while [[ -n "$dev_path" && "$dev_path" == /sys/devices/* ]]; do
    if [[ -w "$dev_path/power/wakeup" ]]; then
      echo enabled > "$dev_path/power/wakeup" 2>/dev/null || true
    fi
    parent="$(dirname "$dev_path")"
    [[ "$parent" == "$dev_path" ]] && break
    dev_path="$parent"
  done
done
EOF
chmod 0755 "$WOL_HELPER_BIN"

cat > "$WOL_SERVICE_FILE" <<EOF
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
[Unit]
Description=agent-tunnel — Persist WoWLAN/WoL and PCIe Wakeup across Reboots
After=network-online.target NetworkManager.service
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=${WOL_HELPER_BIN}

[Install]
WantedBy=multi-user.target
EOF

mkdir -p "$(dirname "$WOL_SLEEP_HOOK")"
cat > "$WOL_SLEEP_HOOK" <<EOF
#!/usr/bin/env bash
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
# Re-arm WoWLAN magic-packet and PCIe wakeup right before S3 suspend and after resume.
case "\${1:-}" in
  pre|post)
    ${WOL_HELPER_BIN} || true
    ;;
esac
EOF
chmod 0755 "$WOL_SLEEP_HOOK"

systemctl daemon-reload 2>/dev/null || true
systemctl enable agent-tunnel-wol.service 2>/dev/null || true
"$WOL_HELPER_BIN" || true

# Disable Wi-Fi power saving (prevents flaky resume & dropped WoWLAN packets)
if [[ -d /etc/NetworkManager/conf.d ]]; then
  cat > "$NM_POWERSAVE_FILE" <<'EOF'
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
[connection]
wifi.powersave = 2
EOF
fi

if command -v nmcli >/dev/null 2>&1; then
  while IFS=: read -r conn_name conn_type conn_dev; do
    if [[ "$conn_type" == "802-11-wireless" && -n "$conn_name" ]]; then
      # Note: 'magic' is 0x8 (0x2 was 'any', which Intel AX200 rejects!)
      nmcli connection modify "$conn_name" 802-11-wireless.wake-on-wlan magic 2>/dev/null && \
        log "  Persisted NetworkManager wake-on-wlan=magic (0x8) on '${conn_name}' (${conn_dev:-saved})" || true
    elif [[ "$conn_type" == "802-3-ethernet" && -n "$conn_name" ]]; then
      nmcli connection modify "$conn_name" 802-3-ethernet.wake-on-lan magic 2>/dev/null && \
        log "  Persisted NetworkManager wake-on-lan=magic on '${conn_name}' (${conn_dev:-saved})" || true
    fi
  done < <(nmcli -t -f NAME,TYPE,DEVICE connection show 2>/dev/null || true)
fi

cat > "$WOL_UDEV_FILE" <<EOF
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
ACTION=="add", SUBSYSTEM=="net", NAME=="en*", RUN+="/usr/sbin/ethtool -s \$name wol g"
ACTION=="add", SUBSYSTEM=="net", NAME=="wl*", RUN+="${WOL_HELPER_BIN}"
EOF

# 3. Scoped Polkit rule for headless systemd-logind Suspend
log "3/5 Installing scoped Polkit suspend rule for user '${TARGET_USER}'..."
mkdir -p /etc/polkit-1/rules.d
cat > "$POLKIT_FILE" <<EOF
// Managed by agent-tunnel scripts/enable_sleep_wake.sh
polkit.addRule(function(action, subject) {
    if ((action.id == "org.freedesktop.login1.suspend" ||
         action.id == "org.freedesktop.login1.suspend-multiple-sessions") &&
        subject.user == "${TARGET_USER}") {
        return polkit.Result.YES;
    }
});
EOF

# 4. Scoped udev rule for hardware RTC wakealarm (scheduled wakeups)
log "4/5 Granting '${TARGET_USER}' write access to /sys/class/rtc/rtc0/wakealarm..."
cat > "$RTC_UDEV_FILE" <<EOF
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
SUBSYSTEM=="rtc", KERNEL=="rtc0", RUN+="/bin/chown root:${TARGET_USER} /sys/class/rtc/rtc0/wakealarm", RUN+="/bin/chmod 0664 /sys/class/rtc/rtc0/wakealarm"
EOF
if [[ -e /sys/class/rtc/rtc0/wakealarm ]]; then
  chown "root:${TARGET_USER}" /sys/class/rtc/rtc0/wakealarm || true
  chmod 0664 /sys/class/rtc/rtc0/wakealarm || true
fi

# 4b. Pre-sleep Strata unload unit (strictly Before=nvidia-suspend.service so KDE/manual sleep is also OOM-safe)
log "4b/5 Installing Strata pre-sleep unload unit (Before=nvidia-suspend.service)..."
cat > "$STRATA_PRESLEEP_BIN" <<EOF
#!/usr/bin/env python3
"""Unload Strata GPU VRAM + host RAM expert store before nvidia-suspend.service snapshots VRAM.

Fast no-op (<20ms) when Strata is not running, already in standby (loaded=false),
when backend is llama.cpp, or when server.power.strata_unload_on_sleep = false.
"""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tomllib
import urllib.error
import urllib.request

CFG_PATH = Path("${CONFIG_FILE}")
BASE_URL = "http://127.0.0.1:8090"
API_KEY = ""
WAIT_SEC = 20

if CFG_PATH.is_file():
    try:
        cfg = tomllib.loads(CFG_PATH.read_text(encoding="utf-8"))
        pwr = cfg.get("server", {}).get("power", {})
        if isinstance(pwr, dict):
            if pwr.get("strata_unload_on_sleep") is False:
                sys.exit(0)
            if pwr.get("strata_unload_wait_sec") is not None:
                WAIT_SEC = max(1, int(round(float(pwr["strata_unload_wait_sec"]))))
        llm = cfg.get("llm", {})
        if isinstance(llm, dict):
            raw = str(llm.get("base_url") or "").strip().rstrip("/")
            if raw:
                BASE_URL = raw[:-3].rstrip("/") if raw.endswith("/v1") else raw
            API_KEY = str(llm.get("api_key") or "").strip()
    except Exception:
        pass

headers = {"Content-Type": "application/json"}
if API_KEY:
    headers["Authorization"] = f"Bearer {API_KEY}"

try:
    req = urllib.request.Request(f"{BASE_URL}/health", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=2.0) as resp:
        health = json.loads(resp.read().decode("utf-8", errors="ignore"))
except Exception:
    sys.exit(0)

if not isinstance(health, dict) or health.get("service") != "strata" or health.get("loaded") is not True:
    sys.exit(0)

print(f"[agent-tunnel-strata-presleep] Unloading Strata at {BASE_URL} (wait={WAIT_SEC}s)...", flush=True)
try:
    req = urllib.request.Request(
        f"{BASE_URL}/unload?wait={WAIT_SEC}",
        data=b"{}",
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=WAIT_SEC + 10.0) as resp:
        body = resp.read().decode("utf-8", errors="ignore").strip()
        print(f"[agent-tunnel-strata-presleep] HTTP {resp.status}: {body}", flush=True)
except urllib.error.HTTPError as exc:
    body = exc.read().decode("utf-8", errors="ignore").strip()
    print(f"[agent-tunnel-strata-presleep] HTTP {exc.code}: {body}", file=sys.stderr, flush=True)
except Exception as exc:
    print(f"[agent-tunnel-strata-presleep] Failed: {exc}", file=sys.stderr, flush=True)
EOF
chmod 0755 "$STRATA_PRESLEEP_BIN"

cat > "$STRATA_PRESLEEP_SERVICE" <<EOF
# Managed by agent-tunnel scripts/enable_sleep_wake.sh
[Unit]
Description=agent-tunnel — Unload Strata GPU/RAM Store before NVIDIA Suspend
Before=nvidia-suspend.service systemd-suspend.service systemd-hibernate.service systemd-suspend-then-hibernate.service systemd-hybrid-sleep.service

[Service]
Type=oneshot
ExecStart=${STRATA_PRESLEEP_BIN}
TimeoutStartSec=35

[Install]
WantedBy=systemd-suspend.service systemd-hibernate.service systemd-suspend-then-hibernate.service systemd-hybrid-sleep.service
EOF

systemctl daemon-reload 2>/dev/null || true
systemctl enable agent-tunnel-strata-presleep.service 2>/dev/null || true

udevadm control --reload-rules 2>/dev/null || true

if [[ "$SKIP_INITRAMFS" != "true" ]] && command -v update-initramfs >/dev/null 2>&1; then
  log "Updating initramfs so NVIDIA kernel module picks up NVreg_TemporaryFilePath=${TMPFS_PATH}..."
  update-initramfs -u
fi

# 5. Update centralized agent-tunnel.toml (or fallback to .env if standalone without toml)
if [[ -f "$CONFIG_FILE" ]]; then
  log "5/5 Enabling auto_sleep_enabled in centralized ${CONFIG_FILE}..."
  python3 - "$CONFIG_FILE" "$IDLE_TIMEOUT" "$TMPFS_PATH" "$TMPFS_SIZE" "$WAKE_URL" <<'PY'
import pathlib, re, sys

cfg_path = pathlib.Path(sys.argv[1])
idle_timeout, tmpfs_path, tmpfs_size, wake_url = sys.argv[2:6]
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

text = replace_in_section(text, "server.power", "auto_sleep_enabled", "true")
text = replace_in_section(text, "server.power", "idle_timeout_sec", str(int(idle_timeout)))
text = replace_in_section(text, "server.power", "vram_tmpfs_path", f'"{tmpfs_path}"')
text = replace_in_section(text, "server.power", "vram_tmpfs_size", f'"{tmpfs_size}"')
if wake_url:
    if re.search(r"(?m)^\[gateway\]\s*$", text):
        gw_url = wake_url.rstrip("/")
        if gw_url.endswith("/wake"):
            gw_url = gw_url[: -len("/wake")].rstrip("/")
        text = replace_in_section(text, "gateway", "public_url", f'"{gw_url}"')
    else:
        text = replace_in_section(text, "hook", "public_url", f'"{wake_url}"')
cfg_path.write_text(text, encoding="utf-8")
PY
  chown "${TARGET_USER}:${TARGET_USER}" "$CONFIG_FILE" 2>/dev/null || true
else
  log "5/5 Updating ${ENV_FILE} with power management settings..."
  python3 - "$ENV_FILE" "$IDLE_TIMEOUT" "$WAKE_URL" "$WAKE_TOKEN" "$TMPFS_PATH" <<'PY'
import pathlib, re, sys

env_path = pathlib.Path(sys.argv[1])
idle_timeout, wake_url, wake_token, tmpfs_path = sys.argv[2:6]
text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""

def upsert(s: str, key: str, val: str) -> str:
    pat = re.compile(rf"(?m)^{re.escape(key)}=.*$")
    line = f"{key}={val}"
    if pat.search(s):
        return pat.sub(line, s)
    return (s.rstrip("\n") + "\n" + line + "\n").lstrip("\n")

text = upsert(text, "AGENT_TUNNEL_POWER_AUTO_SLEEP_ENABLED", "true")
text = upsert(text, "AGENT_TUNNEL_POWER_IDLE_TIMEOUT_SEC", idle_timeout)
text = upsert(text, "AGENT_TUNNEL_POWER_VRAM_TMPFS_PATH", tmpfs_path)
if wake_url:
    text = upsert(text, "AGENT_TUNNEL_WAKE_SERVICE_URL", wake_url)
if wake_token:
    text = upsert(text, "AGENT_TUNNEL_WAKE_SERVICE_TOKEN", wake_token)
env_path.write_text(text, encoding="utf-8")
PY
  chown "${TARGET_USER}:${TARGET_USER}" "$ENV_FILE" 2>/dev/null || true
fi

CUR_NV_PATH="$(grep -E '^TemporaryFilePath:' /proc/driver/nvidia/params 2>/dev/null | awk -F': ' '{print $2}' | tr -d '"' || true)"
REBOOT_NOTE=""
if [[ "$CUR_NV_PATH" != "$TMPFS_PATH" ]]; then
  REBOOT_NOTE="NOTE: Current NVIDIA kernel driver still has TemporaryFilePath='${CUR_NV_PATH:-/var}'.
      Reboot ONCE so NVreg_TemporaryFilePath=${TMPFS_PATH} becomes active before using S3 sleep!"
fi

WOWLAN_STATUS="unavailable"
if command -v iw >/dev/null 2>&1 && [[ -d /sys/class/ieee80211/phy0 ]]; then
  WOWLAN_STATUS="$(iw phy phy0 wowlan show 2>/dev/null | tr '\n' ' ' | sed 's/  */ /g' || true)"
fi

cat <<EOF

========================================================================
agent-tunnel Desktop Sleep/Wake Host Setup COMPLETE!
  VRAM tmpfs mount : ${TMPFS_PATH} (${TMPFS_SIZE})
  Modprobe config  : ${MODPROBE_FILE}
  Polkit suspend   : ${POLKIT_FILE}
  RTC wakealarm    : ${RTC_UDEV_FILE}
  WoWLAN / WoL     : ${WOL_SERVICE_FILE} + ${WOL_SLEEP_HOOK}
  Strata pre-sleep : ${STRATA_PRESLEEP_SERVICE} (Before=nvidia-suspend.service)
  Wi-Fi powersave  : ${NM_POWERSAVE_FILE} (disabled)
  phy0 WoWLAN live : ${WOWLAN_STATUS}
  Auto-sleep idle  : ${IDLE_TIMEOUT}s
${REBOOT_NOTE}

Note on Wi-Fi vs Wired Ethernet wake reliability:
  Ensure BIOS/UEFI has "Power On By PCI-E / PME" enabled.
  If your AP or NetworkManager still drops Wi-Fi association during S3,
  connecting wired Ethernet provides 100% deterministic WoL.

Restart user service as ${TARGET_USER}:
  systemctl --user restart agent-tunnel.service

Verify NVIDIA tmpfs after reboot:
  grep -E 'PreserveVideoMemory|TemporaryFilePath' /proc/driver/nvidia/params
========================================================================
EOF
