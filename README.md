# agent-tunnel

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](./LICENSE)

Native Linux (`systemd`, zero Docker), modular **3-component** headless orchestration platform connecting your phone or browser over **Tailscale** to `N` isolated parallel coding-agent sessions (**Antigravity**, **OpenCode** backed by local `llama.cpp`, **Codex**, and custom `[agents.*]` ACP CLIs) with Sleep-on-Idle & Wake-on-Message support.

## Architecture

![agent-tunnel 3-Component Architecture](./docs/architecture.png)

## 3 Self-Contained Components

Every component is cleanly isolated and can be deployed **independently to different machines**, wired together by one centralized [`agent-tunnel.toml`](./agent-tunnel.example.toml) configuration file:

```text
agent-tunnel/
├── agent-tunnel.example.toml     # Centralized config template connecting server, hook & client
├── agent-tunnel.toml             # Active deployment topology & shared config (gitignored)
├── config/
│   └── loader.py                 # Zero-dependency stdlib TOML loader (Python 3.11+)
├── server/                       # 1. SERVER — Desktop / GPU Workstation Orchestrator
│   ├── pyproject.toml            # Standalone Python package
│   ├── deploy.sh                 # Local or remote SSH server deployment
│   ├── backend/                  # FastAPI, FastMCP, drivers, PowerManager, SQLite, worktrees
│   ├── systemd/                  # Reference systemd unit template
│   ├── scripts/                  # enable_tailscale.sh, enable_sleep_wake.sh (RAM-tmpfs VRAM + WoWLAN)
│   └── tests/                    # Server & lifecycle pytest suite
├── hook/                         # 2. HOOK — Always-On Wake-on-LAN Sentinel (e.g. Raspberry Pi)
│   ├── pi_wake_server.py         # Zero-dependency stdlib HTTP + UDP WoL + backup schedule daemon
│   ├── install.sh                # Local systemd + tailscale serve installer
│   ├── deploy.sh                 # Deploy standalone hook/ over SSH (or --local)
│   └── tests/                    # Standalone hook pytest suite
├── client/                       # 3. CLIENT — Mobile/Web PWA (Bundled or Standalone Host)
│   ├── package.json              # Standalone React + Vite + Tailwind + Vitest project
│   ├── deploy.sh                 # Build + generate runtime-config.json (+ optional static host deploy)
│   ├── public/                   # Offline-capable Service Worker (sw.js) & manifest
│   └── src/                      # Chat, Visualize, auto-wake controller, cross-origin API/WS resolver
├── scripts/agent-tunnel-ctl.sh   # Unified monorepo controller (install/uninstall/deploy/audit)
├── install.sh / uninstall.sh     # Atomic transactional installer & zero-leftover uninstaller
└── .state/                       # ALL mutable runtime state (gitignored)
```

## Quick Start

```bash
cp agent-tunnel.example.toml agent-tunnel.toml
# Edit agent-tunnel.toml with your server, hook (Pi), and client settings

# Deploy individual components to their target machines:
./client/deploy.sh                # Build client/dist + runtime-config.json (or --target user@host:/var/www)
./server/deploy.sh                # Stage server systemd unit & dependencies (or --ssh user@gpu-box)
./hook/deploy.sh                  # Deploy zero-dep hook/ over SSH to [hook].ssh_target

# Or use the unified controller:
./scripts/agent-tunnel-ctl.sh deploy all
```

### Desktop Host Setup (Tailscale + Sleep/Wake + Headless Reboot Resilience)

```bash
# 1. Expose server privately over Tailscale HTTPS:
./server/scripts/enable_tailscale.sh

# 2. Enable 56 GiB RAM-tmpfs NVIDIA VRAM preserve (instant-warm llama-server across S3),
#    persistent WoWLAN magic-packet + PCIe wakeup chain + Ethernet WoL, Wi-Fi powersave=off,
#    scoped Polkit suspend, and RTC wakealarm permissions:
sudo ./server/scripts/enable_sleep_wake.sh
systemctl --user restart agent-tunnel.service

# 3. (Optional) If using Antigravity (`agy`) after unattended reboots before desktop login,
#    create a file-backed OAuth token once without a desktop keyring:
DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --no-browser
```

> **Tip for S3 wake reliability:** Enable **"Power On By PCI-E / PME"** in BIOS/UEFI. If your Wi-Fi AP or NetworkManager drops Wi-Fi association during S3 suspend, connecting wired Ethernet (and listing all NIC MACs in `[server].macs`) provides 100% deterministic Wake-on-LAN via `hook/`.

## Verification & Tests

```bash
# Run all server + hook + centralized config tests
uv run pytest -v

# Run standalone client unit tests & production build
npm --prefix client test -- --run && npm --prefix client run build
```

## License

Licensed under the [MIT + No Capture License (MITNC-1.1)](./LICENSE) (`LicenseRef-MITNC-1.1`).
