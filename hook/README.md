# `hook/` — Always-On Wake-on-LAN Webhook Component

Zero-dependency (Python 3 stdlib only) LAN Wake-on-LAN / WoWLAN webhook service designed to run 24/7 on a low-power LAN device (e.g., Raspberry Pi) behind `tailscale serve --bg --set-path /wake`.

## Features
- **Zero third-party packages:** Runs directly on system Python 3.9+ (3.11+ for direct TOML config loading).
- **Strict auth & CORS:** Verifies `Tailscale-User-Login`, optional `X-Wake-Token`, and explicit origin allowlist (`Access-Control-Allow-Origin`).
- **Coalesced WoL bursts:** Emits 102-byte UDP magic packets (`6× 0xFF + 16× MAC`) over both UDP ports `9` and `7` across Wi-Fi & Ethernet MACs and LAN broadcast/directed targets.
- **Reboot-resilient systemd service:** Installs with `loginctl enable-linger`, `Restart=always`, and `StartLimitIntervalSec=0`.
- **Backup scheduled wakeup timer:** Persists `next_wake_at` pushed by `server/` before sleep and fires a redundant WoL packet as backup to hardware RTC.

## Deploy
```bash
# Deploy over SSH to [hook].ssh_target defined in agent-tunnel.toml
./hook/deploy.sh

# Or install directly on the hook host
./hook/deploy.sh --local --config /path/to/agent-tunnel.toml
```
