# agent-tunnel

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](./LICENSE)

Native Linux (`systemd`, zero Docker), modular **4-component** headless orchestration platform connecting your phone or browser over **Tailscale** through an always-on **24/7 Edge Staging Gateway** (`gateway/` — Rust or Python) and optional **24/7 Media Storage Tier** (`storage/` — Rust) to `N` isolated parallel coding-agent sessions (**Antigravity**, **DeepSeek Harness (`dsh`)** backed by local **Strata**, **OpenCode** backed by `llama.cpp`, **Codex**, and custom `[agents.*]` ACP CLIs) on a sleep-on-idle GPU workstation (`server/`).

## Highlights

- **Always-On 24/7 UX (Zero Sleep-Wake Friction):** Mobile/web clients talk exclusively to `gateway/` (e.g., a Raspberry Pi behind `tailscale serve`). Browsing fleet status, chat history, approval gates, and cached `Visualize` pages serves in milliseconds from SQLite WAL + disk `viz_cache/` **without waking the desktop** (`wake_on_app_open = false`).
- **Dual-Runtime Edge Gateway (1-Flag Rust / Python Switch):** Run the ultra-lean **Rust** gateway (`gateway/rust/`, `5.1 MiB` ARM64 binary, ~7.5 MiB PSS, zero Python runtime dependencies on the Pi) or flip back to the **Python** FastAPI gateway with a single config key (`[gateway].runtime = "rust" | "python"`). Both share the exact same SQLite WAL database (`gateway.db`), `viz_cache/`, and canonical wire contract ([`protocol/worker_tunnel.json`](./protocol/worker_tunnel.json)).
- **Durable Staging & Automatic Wake:** Sending a prompt, creating a session, or tapping an approval gate while the desktop sleeps immediately stages the command in a durable FIFO outbox (with `X-Idempotency-Key`), triggers Wake-on-LAN / WoWLAN, and drains in order once the workstation resumes.
- **Activity-Aware Sleep, Stackable `+1hr` Keep-Awake & DST-Safe Cron Wakeups:** Active `RUNNING`/`QUEUED` agents and unlocked local KDE desktops automatically block auto-sleep; tap **`+1hr`** in the PWA to cumulatively stack Keep-Awake holds (up to 24h) or schedule recurring 5-field cron / one-shot wakeups backed by hardware RTC + Pi backup wake sync.
- **Multimodal Inputs, Inline PDF/Media Cards & 4th-Tier Rust Storage (`storage/`):** Attach images, videos (auto-extracted storyboard frames), audio, PDFs (Page-1 WebP previews + full-screen lightbox), and files from mobile/web. Direct-to-Storage presigned uploads (`protocol/storage_presign.json`) keep large binaries off the Pi while agents publish outputs cleanly via `board_publish_media`.
- **Fast Local GPU Models (Strata / `llama.cpp` + Vision + Headless Browser MCP):** Switch local models in 1 command (`agent-tunnel llm use <profile>`), including **Strata + DeepSeek-V4.1-Flash (`dsh`)** with automatic `mmproj` vision detection, pre-sleep VRAM/RAM unload (`agent-tunnel-strata-presleep.service`), optional `@playwright/mcp` browser tools (`agent-tunnel setup-browser-mcp`), and live `tok/s` + Vision monitoring (`agent-tunnel doctor` & Quota Dashboard).
- **Pure-Compute Loopback Worker:** `server/` binds strictly to `127.0.0.1:8443` with **zero inbound exposure** and dials outbound to `gateway/` over an authenticated Tailscale `WSS /internal/worker/link` tunnel with active heartbeat drop detection.

## Architecture

![agent-tunnel 3-Component Architecture](./docs/architecture.png)

## How `WorkerTunnel` & Sleep-Aware Routing Work

### 1. Outbound `WorkerTunnel` & Request Routing

Because the Desktop workstation binds strictly to `127.0.0.1:8443` (zero inbound ports or Tailscale ACL rules from the Pi), **Desktop dials outbound to the Raspberry Pi** over a single authenticated WebSocket (`WSS /internal/worker/link`) via [`WorkerLinkClient`](./server/backend/worker_link.py) ↔ [`WorkerTunnel`](./gateway/rust/src/tunnel.rs) (or Python [`tunnel.py`](./gateway/tunnel.py)), validated against the single shared schema [`protocol/worker_tunnel.json`](./protocol/worker_tunnel.json).

![Outbound WorkerTunnel and Sleep-Aware Request Routing](./docs/worker-tunnel.png)

| Request Class | Endpoints | While Desktop Sleeps | Wakes Desktop? |
| :--- | :--- | :--- | :--- |
| **Cached Reads** | `GET /api/v1/fleet`, `/sessions/{id}`, `/providers`, `/repos`, `/quotas`, `/power/status`, `/s/{id}/viz/*` | Served in milliseconds from Pi SQLite mirror + `viz_cache/` (with staged `QUEUED` chat merged in) | **No** *(unless `wake_on_app_open = true`)* |
| **Stageable Writes** | `POST /sessions/{id}/steer`, `/gates/{id}/resolve`, `/yolo`, `/archive`, `/agents`, `/schedules`, `DELETE /sessions/{id}` | Persisted to SQLite outbox with `X-Idempotency-Key`, echoed as `QUEUED`, drained FIFO on reconnect | **Yes** (WoL bursts) |
| **New Sessions** | `POST /api/v1/sessions` | Mints provisional `sess_<hex>` mirror entry + stages creation in outbox so follow-up prompts work before wake | **Yes** (WoL bursts) |
| **Live-Only Ops** | `POST /sessions/{id}/land`, `/merge-slice`, `/power/keep-awake`, `/preview/{id}/*` | Returns `503` (*"Desktop is waking up — retry shortly"*) | **Yes** (WoL bursts) |

### 2. Routing a Message While Desktop Sleeps

When Desktop enters S3 sleep, mobile writes never hang or fail—the Pi stages them durably in SQLite, wakes the workstation with Wake-on-LAN, and drains them strictly FIFO as soon as Desktop reconnects outbound:

![End-to-End Message Flow While Desktop Sleeps](./docs/sleep-message-flow.png)

### 3. Worker Lifecycle FSM & Sleep Watchdog

[`WorkerLifecycleManager`](./gateway/rust/src/worker_fsm.rs) coalesces concurrent wake requests and handles both graceful S3 suspends (`worker_sleeping` + RTC) and abrupt silent drops (`8s` ping / `25s` watchdog + `X-Idempotency-Key` safe retries):

![Worker Lifecycle FSM and Sleep Watchdog](./docs/worker-lifecycle.png)

## Rust Edge Gateway (Raspberry Pi 5 Benchmarks)

Flip `[gateway].runtime = "rust"` in `agent-tunnel.toml` (or pass `--runtime rust` to `./gateway/deploy.sh`) to cross-compile and deploy the single-binary Rust gateway (`axum` + `tokio` + dedicated SQLite WAL actor + `rustls`), leaving zero Python runtime processes on the Pi.

Measured apples-to-apples on a **Raspberry Pi 5 (ARM64)** against the live production `gateway.db`:

| Metric | Python Gateway (FastAPI) | Rust Gateway (Axum) | Gain |
| :--- | ---: | ---: | :--- |
| **PSS Memory / Private Heap** | `52.2 MiB` / `42.5 MiB` | **`7.5 MiB` / `3.9 MiB`** | **6.9× / 10.9× less RAM** |
| **Runtime Disk Footprint** | `67 MiB` (`.venv`) | **`5.1 MiB`** single binary | **13.1× smaller** |
| **Cold Start (app ready / total)** | `530.5 ms` / `756.9 ms` | **`4.4 ms` / `45.1 ms`** | **120× / 16.8× faster** |
| **CPU Time (4,800-req KA bench)** | `4.02 s` | **`0.53 s`** | **7.5× less CPU** |
| **Idle CPU (80-min steady state)** | `~0.15%` of 1 core | **`~0.015%`** of 1 core | **~10× lower idle CPU** |
| **`GET /api/v1/gateway/status` (c=8)** | `1,986 RPS` · p50 `3.80 ms` | **`7,671 RPS`** · p50 **`0.80 ms`** | **3.86× RPS** |
| **`GET /` SPA `index.html` (c=8)** | `773 RPS` · p50 `10.14 ms` | **`6,806 RPS`** · p50 **`0.88 ms`** | **8.8× RPS** |

## 4 Self-Contained Components

Every component is cleanly isolated and can be deployed **independently to different machines**, wired together by one centralized [`agent-tunnel.toml`](./agent-tunnel.example.toml) configuration file:

```text
agent-tunnel/
├── agent-tunnel.example.toml     # Centralized config template connecting server, gateway, storage & client
├── agent-tunnel.toml             # Active deployment topology & shared config (gitignored)
├── config/
│   └── loader.py                 # Zero-dependency stdlib TOML loader (Python 3.11+)
├── protocol/
│   ├── worker_tunnel.json        # Canonical WorkerTunnel WSS JSON contract + 7 golden fixtures (Python & Rust)
│   └── storage_presign.json      # Canonical HMAC-SHA256 Storage presign contract + golden fixtures (Python & Rust)
├── server/                       # 1. SERVER — Desktop / GPU Workstation Orchestrator (Loopback 127.0.0.1)
│   ├── pyproject.toml            # Standalone Python package (with optional [imaging] Pillow extra)
│   ├── deploy.sh                 # Local or remote SSH server deployment (--with-local-llm supported)
│   ├── backend/                  # FastAPI (routes/), FastMCP, drivers (agy/codex/dsh/opencode), media pipeline, PowerManager, cron Scheduler
│   ├── systemd/                  # Reference systemd unit template
│   ├── scripts/                  # enable_sleep_wake.sh (RAM-tmpfs VRAM + Strata pre-sleep + WoWLAN), enable_tailscale.sh (direct mode)
│   └── tests/                    # Server, media, dsh/Strata, cron scheduler, power & lifecycle pytest suite
├── gateway/                      # 2. GATEWAY — Always-On 24/7 Edge Staging & Routing Tier (Raspberry Pi / LAN)
│   ├── rust/                     # Rust gateway crate (Axum/Tokio/SQLite actor, build.rs codegen, zig cc ARM64 build)
│   ├── app.py / routes/          # Python fallback runtime (FastAPI/Uvicorn; runtime="python")
│   ├── store.py / outbox.py      # SQLite WAL read mirror, viz cache, FIFO idempotent command outbox
│   ├── presign.py                # HMAC presign minting for direct-to-storage mobile uploads
│   ├── tunnel.py / transport.py  # Outbound Desktop->Gateway WSS tunnel + unified UpstreamTransport
│   ├── replicator.py             # Live frame replication & fleet/viz cache sync
│   ├── worker_fsm.py / wol.py    # Lazy-wake lifecycle FSM + UDP WoL magic packets
│   ├── install.sh / deploy.sh    # Self-contained systemd + tailscale serve + ntfy installer & SSH deployer (1-flag runtime flip)
│   └── tests/                    # Gateway unit, WoL, protocol conformance & Python<->Rust cross-process E2E tests
├── storage/                      # 3. STORAGE — Optional 24/7 Media & File Storage Tier (Rust, ~1.7 MiB binary)
│   ├── Cargo.toml / src/         # Axum/Tokio object store: chunked uploads, HTTP 206 Range streaming, orphan GC
│   ├── install.sh / deploy.sh    # Self-contained systemd + tailscale serve installer & SSH deployer (x86_64 & ARM64)
│   └── tests/                    # Rust integration & presign contract tests
├── client/                       # 4. CLIENT — Mobile/Web PWA (Served by Gateway, Server, or Standalone)
│   ├── package.json              # Standalone React + Vite + Tailwind + Vitest project
│   ├── deploy.sh                 # Build + generate runtime-config.json (+ optional static host deploy)
│   ├── public/                   # Offline-capable Service Worker (sw.js) & manifest
│   └── src/                      # Chat, MediaCards + PDF Lightbox, Visualize, ScheduleModal, +1hr Keep-Awake, Quota Dashboard
├── scripts/
│   ├── agent-tunnel-ctl.sh       # Unified monorepo controller (install/uninstall/deploy/llm/doctor/migrate-state/setup-browser-mcp/audit)
│   ├── llama-server-launch.py    # Config-driven local GPU launcher (Strata & llama.cpp)
│   └── migrate-state.py          # Atomic state migrator (<repo>/.state -> ~/.local/state/agent-tunnel)
├── install.sh / uninstall.sh     # Atomic transactional installer & zero-leftover uninstaller
└── .state/                       # Default dev/test mutable state dir (override via [server].state_dir or AGENT_TUNNEL_HOME; gitignored)
```

## Quick Start

```bash
cp agent-tunnel.example.toml agent-tunnel.toml
# Edit agent-tunnel.toml with your server, gateway (Pi), storage (optional), and client settings
# Set [gateway].runtime = "rust" (recommended for Pi) or "python" (fallback)

# Optional OS tools on desktop for video storyboards & PDF Page-1 WebP previews:
sudo apt install ffmpeg poppler-utils

# Deploy individual components to their target machines:
./client/deploy.sh                # Build client/dist + runtime-config.json (or --target user@host:/var/www)
./server/deploy.sh --enable-service --with-local-llm  # Stage desktop server (+ optional local LLM service)
./gateway/deploy.sh               # Deploy gateway/ (+ client/dist + optional 24/7 ntfy) over SSH to [gateway].ssh_target
./storage/deploy.sh               # (Optional) Deploy storage/ Rust binary over SSH to [storage].ssh_target

# Switch Pi gateway runtime on demand with 1 flag:
./gateway/deploy.sh --runtime rust
./gateway/deploy.sh --runtime python

# Or use the unified controller:
./scripts/agent-tunnel-ctl.sh deploy all
agent-tunnel doctor               # Live 4-tier health, LLM tok/s, Vision, storage & toolchain check
agent-tunnel llm list             # Inspect configured local GPU profiles & live Strata/llama telemetry
agent-tunnel setup-browser-mcp    # (Optional) Install local @playwright/mcp headless browser for @deepseek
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
# Run Rust gateway & storage builds and integration tests
cargo test --manifest-path gateway/rust/Cargo.toml
cargo test --manifest-path storage/Cargo.toml

# Run all server + gateway + media + dsh/Strata + config tests
uv run pytest -v

# Run standalone client unit tests & production build
npm --prefix client test -- --run && npm --prefix client run build

# Live 4-tier health & monitoring check
agent-tunnel doctor
```

## License

Licensed under the [MIT + No Capture License (MITNC-1.1)](./LICENSE) (`LicenseRef-MITNC-1.1`).
