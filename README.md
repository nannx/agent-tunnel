# agent-tunnel

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](./LICENSE)

Native Linux (`systemd`, zero Docker), modular **3-component** headless orchestration platform connecting your phone or browser over **Tailscale** through an always-on **24/7 Edge Staging Gateway** (`gateway/`) to `N` isolated parallel coding-agent sessions (**Antigravity**, **OpenCode** backed by local `llama.cpp`, **Codex**, and custom `[agents.*]` ACP CLIs) on a sleep-on-idle GPU workstation (`server/`).

## Architecture

![agent-tunnel 3-Component Architecture](./docs/architecture.png)

- **Always-On 24/7 UX (Zero Sleep-Wake Friction):** Mobile/web clients talk exclusively to `gateway/` (e.g., a Raspberry Pi behind `tailscale serve`). Browsing fleet status, chat history, approval gates, and cached `Visualize` pages serves in ~10–25 ms from SQLite WAL + disk `viz_cache/` **without waking the desktop** (`wake_on_app_open = false`).
- **Durable Staging & Automatic Wake:** Sending a prompt, creating a session, or tapping an approval gate while the desktop sleeps immediately stages the command in a durable FIFO outbox (with `X-Idempotency-Key`), triggers Wake-on-LAN / WoWLAN, and drains in order once the workstation resumes.
- **Pure-Compute Loopback Worker:** `server/` binds strictly to `127.0.0.1:8443` with **zero inbound exposure** and dials outbound to `gateway/` over an authenticated Tailscale `WSS /internal/worker/link` tunnel with heartbeat drop detection.

## How `WorkerTunnel` & Sleep-Aware Routing Work

### 1. Outbound `WorkerTunnel` & Request Routing

Because the Desktop workstation binds strictly to `127.0.0.1:8443` (zero inbound ports or Tailscale ACL rules from the Pi), **Desktop dials outbound to the Raspberry Pi** over a single authenticated WebSocket (`WSS /internal/worker/link`) via [`WorkerLinkClient`](./server/backend/worker_link.py) ↔ [`WorkerTunnel`](./gateway/tunnel.py).

![Outbound WorkerTunnel and Sleep-Aware Request Routing](./docs/worker-tunnel.png)

| Request Class | Endpoints | While Desktop Sleeps | Wakes Desktop? |
| :--- | :--- | :--- | :--- |
| **Cached Reads** | `GET /api/v1/fleet`, `/sessions/{id}`, `/providers`, `/repos`, `/s/{id}/viz/*` | Served in ~10–25 ms from Pi SQLite mirror + `viz_cache/` (with staged `QUEUED` chat merged in) | **No** *(unless `wake_on_app_open = true`)* |
| **Stageable Writes** | `POST /sessions/{id}/steer`, `/gates/{id}/resolve`, `/yolo`, `/archive`, `/agents`, `/schedules`, `DELETE /sessions/{id}` | Persisted to SQLite outbox with `X-Idempotency-Key`, echoed as `QUEUED`, drained FIFO on reconnect | **Yes** (WoL bursts) |
| **New Sessions** | `POST /api/v1/sessions` | Mints provisional `sess_<hex>` mirror entry + stages creation in outbox so follow-up prompts work before wake | **Yes** (WoL bursts) |
| **Live-Only Git Ops** | `POST /sessions/{id}/land`, `/merge-slice` | Returns `503` (*"Desktop is waking up — retry shortly"*) | **Yes** (WoL bursts) |

### 2. Routing a Message While Desktop Sleeps

When Desktop enters S3 sleep, mobile writes never hang or fail—the Pi stages them durably in SQLite, wakes the workstation with Wake-on-LAN, and drains them strictly FIFO as soon as Desktop reconnects outbound:

![End-to-End Message Flow While Desktop Sleeps](./docs/sleep-message-flow.png)

### 3. Worker Lifecycle FSM & Sleep Watchdog

[`WorkerLifecycleManager`](./gateway/worker_fsm.py) coalesces concurrent wake requests and handles both graceful S3 suspends (`worker_sleeping` + RTC) and abrupt silent drops (`8s` ping / `25s` watchdog + `X-Idempotency-Key` safe retries):

![Worker Lifecycle FSM and Sleep Watchdog](./docs/worker-lifecycle.png)

## 3 Self-Contained Components

Every component is cleanly isolated and can be deployed **independently to different machines**, wired together by one centralized [`agent-tunnel.toml`](./agent-tunnel.example.toml) configuration file:

```text
agent-tunnel/
├── agent-tunnel.example.toml     # Centralized config template connecting server, gateway & client
├── agent-tunnel.toml             # Active deployment topology & shared config (gitignored)
├── config/
│   └── loader.py                 # Zero-dependency stdlib TOML loader (Python 3.11+)
├── server/                       # 1. SERVER — Desktop / GPU Workstation Orchestrator (Loopback 127.0.0.1)
│   ├── pyproject.toml            # Standalone Python package
│   ├── deploy.sh                 # Local or remote SSH server deployment
│   ├── backend/                  # FastAPI (routes/), FastMCP, drivers, PowerManager, WorkerLink, SQLite, worktrees
│   ├── systemd/                  # Reference systemd unit template
│   ├── scripts/                  # enable_sleep_wake.sh (RAM-tmpfs VRAM + WoWLAN), enable_tailscale.sh (direct mode)
│   └── tests/                    # Server & lifecycle pytest suite
├── protocol/
│   └── worker_tunnel.json        # Canonical WorkerTunnel WSS JSON frame contract (shared by Python & Rust)
├── gateway/                      # 2. GATEWAY — Always-On 24/7 Edge Staging & Routing Tier (Raspberry Pi / LAN)
│   ├── rust/                     # Optional Rust gateway (Axum/Tokio/SQLite, single 4.9 MiB ARM64 binary; runtime="rust")
│   ├── app.py / routes/          # Python fallback runtime (FastAPI/Uvicorn; runtime="python")
│   ├── store.py / outbox.py      # SQLite WAL read mirror, viz cache, FIFO idempotent command outbox
│   ├── tunnel.py / transport.py  # Outbound Desktop->Gateway WSS tunnel + unified UpstreamTransport
│   ├── replicator.py             # Live frame replication & fleet/viz cache sync
│   ├── worker_fsm.py / wol.py    # Lazy-wake lifecycle FSM + UDP WoL magic packets
│   ├── install.sh / deploy.sh    # Self-contained systemd + tailscale serve + ntfy installer & SSH deployer (1-flag runtime flip)
│   └── tests/                    # Gateway unit, WoL, and real TCP/WSS E2E pytest suite
├── client/                       # 3. CLIENT — Mobile/Web PWA (Served by Gateway, Server, or Standalone)
│   ├── package.json              # Standalone React + Vite + Tailwind + Vitest project
│   ├── deploy.sh                 # Build + generate runtime-config.json (+ optional static host deploy)
│   ├── public/                   # Offline-capable Service Worker (sw.js) & manifest
│   └── src/                      # Chat, Visualize, gateway-aware WS stream, direct-mode fallback
├── scripts/agent-tunnel-ctl.sh   # Unified monorepo controller (install/uninstall/deploy/llm/audit)
├── install.sh / uninstall.sh     # Atomic transactional installer & zero-leftover uninstaller
└── .state/                       # ALL mutable runtime state (gitignored)
```

## Quick Start

```bash
cp agent-tunnel.example.toml agent-tunnel.toml
# Edit agent-tunnel.toml with your server, gateway (Pi), and client settings

# Deploy individual components to their target machines:
./client/deploy.sh                # Build client/dist + runtime-config.json (or --target user@host:/var/www)
./server/deploy.sh                # Stage desktop server systemd unit & dependencies (loopback 127.0.0.1:8443)
./gateway/deploy.sh               # Deploy gateway/ (+ client/dist + optional 24/7 ntfy) over SSH to [gateway].ssh_target

# Or use the unified controller:
./scripts/agent-tunnel-ctl.sh deploy all
```

### Desktop Host Setup (Sleep/Wake + Headless Reboot Resilience)

```bash
# 1. Enable 56 GiB RAM-tmpfs NVIDIA VRAM preserve (instant-warm llama-server across S3),
#    persistent WoWLAN magic-packet + PCIe wakeup chain + Ethernet WoL, Wi-Fi powersave=off,
#    scoped Polkit suspend, and RTC wakealarm permissions:
sudo ./server/scripts/enable_sleep_wake.sh
systemctl --user restart agent-tunnel.service

# 2. (Optional — direct mode without gateway/ only) Expose desktop server directly over Tailscale HTTPS:
#    Not needed when [gateway].enabled = true, since desktop connects outbound via WorkerTunnel.
./server/scripts/enable_tailscale.sh --force

# 3. (Optional) If using Antigravity (`agy`) after unattended reboots before desktop login,
#    create a file-backed OAuth token once without a desktop keyring:
DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --no-browser
```

> **Tip for S3 wake reliability:** Enable **"Power On By PCI-E / PME"** in BIOS/UEFI. If your Wi-Fi AP or NetworkManager drops Wi-Fi association during S3 suspend, connecting wired Ethernet (and listing all NIC MACs in `[server].macs`) provides 100% deterministic Wake-on-LAN via `gateway/`.

## Verification & Tests

```bash
# Run all server + gateway + centralized config tests
uv run pytest -v

# Run Rust gateway integration & protocol conformance tests
cargo test --manifest-path gateway/rust/Cargo.toml

# Run standalone client unit tests & production build
npm --prefix client test -- --run && npm --prefix client run build
```

## License

Licensed under the [MIT + No Capture License (MITNC-1.1)](./LICENSE) (`LicenseRef-MITNC-1.1`).
