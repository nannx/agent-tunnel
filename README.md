# agent-tunnel

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](./LICENSE)

Native Linux (`systemd`, zero Docker), modular **3-component** headless orchestration platform connecting your phone or browser over **Tailscale** through an always-on **24/7 Edge Staging Gateway** (`gateway/`) to `N` isolated parallel coding-agent sessions (**Antigravity**, **OpenCode** backed by local `llama.cpp`, **Codex**, and custom `[agents.*]` ACP CLIs) on a sleep-on-idle GPU workstation (`server/`).

## Architecture

![agent-tunnel 3-Component Architecture](./docs/architecture.png)

- **Always-On 24/7 UX (Zero Sleep-Wake Friction):** Mobile/web clients talk exclusively to `gateway/` (e.g., a Raspberry Pi behind `tailscale serve`). Browsing fleet status, chat history, approval gates, and cached `Visualize` pages serves in ~10–25 ms from SQLite WAL + disk `viz_cache/` **without waking the desktop** (`wake_on_app_open = false`).
- **Durable Staging & Automatic Wake:** Sending a prompt, creating a session, or tapping an approval gate while the desktop sleeps immediately stages the command in a durable FIFO outbox (with `X-Idempotency-Key`), triggers Wake-on-LAN / WoWLAN, and drains in order once the workstation resumes.
- **Pure-Compute Loopback Worker:** `server/` binds strictly to `127.0.0.1:8443` with **zero inbound exposure** and dials outbound to `gateway/` over an authenticated Tailscale `WSS /internal/worker/link` tunnel with heartbeat drop detection.

## How `WorkerTunnel` & Sleep-Aware Routing Work

### 1. Outbound Multiplexed `WorkerTunnel` (`WSS /internal/worker/link`)

Because the Desktop workstation binds strictly to `127.0.0.1:8443` (zero inbound ports or Tailscale ACL rules from the Pi), **Desktop dials outbound to the Raspberry Pi** via `WorkerLinkClient` ([`server/backend/worker_link.py`](./server/backend/worker_link.py)) and connects to `WorkerTunnel` ([`gateway/tunnel.py`](./gateway/tunnel.py)).

A single authenticated WebSocket (`X-Gateway-Token`) multiplexes four channels:
1. **HTTP RPC (`http_request` / `http_response`):** Pi sends serialized HTTP requests (with `req_id` and base64 body); Desktop executes them **in-process** via `httpx.ASGITransport(app=app)` without ever leaving loopback, and returns the matching response frame.
2. **Real-Time Event Stream (`stream_frame`):** Desktop's `EventStore.pump_mobile_stream(since_seq)` replays missed `seq_id` events on connect and streams live chat/agent/visualize frames to Pi's SQLite mirror and connected clients.
3. **Heartbeat Watchdog (`ping` / `pong`):** Desktop sends a JSON `ping` every **8 s**; Pi enforces a **25 s** receive timeout (`heartbeat_timeout_sec`) to detect silent S3 suspends or half-open sockets.
4. **Lifecycle Signals (`gateway_hello` / `worker_sleeping`):** Pi sends `gateway_hello(since_seq)` on connect; Desktop sends `worker_sleeping(next_wake_at)` right before S3 suspend.

```mermaid
flowchart LR
    Phone["Phone / Browser PWA"]

    subgraph Pi["24/7 Edge Staging Gateway (Raspberry Pi)"]
        direction TB
        TS["Tailscale Serve (HTTPS :8443)"]
        Routes["Gateway Routes (gateway/routes/)"]
        Store[("GatewayStore SQLite WAL + viz_cache/")]
        Outbox["OutboxDrainer (FIFO + X-Idempotency-Key)"]
        FSM["WorkerLifecycleManager FSM + WoL"]
        Transport["UpstreamTransport"]
        Tunnel["WorkerTunnel (WSS /internal/worker/link)"]

        TS --> Routes
        Routes --> Store
        Routes --> Outbox
        Routes --> Transport
        Outbox --> Store
        Outbox --> FSM
        Outbox --> Transport
        Transport --> Tunnel
    end

    subgraph Desktop["Sleep-on-Idle GPU Workstation (Loopback 127.0.0.1:8443)"]
        direction TB
        WLC["WorkerLinkClient (Outbound WSS Dialer)"]
        ASGI["httpx.ASGITransport -> FastAPI (In-Process)"]
        Pump["EventStore.pump_mobile_stream(since_seq)"]
        Power["PowerManager (S3 / RTC / D-Bus / Clock-Skew)"]

        WLC --> ASGI
        Pump --> WLC
        Power --> WLC
    end

    Phone <-->|"HTTPS API + WS /api/v1/stream"| TS
    WLC ==>|"Outbound WSS (http_request/response, stream_frame, ping/pong, worker_sleeping)"| Tunnel
    FSM -.->|"UDP Magic Packets (Ports 9 & 7)"| Desktop
```

### 2. How the Pi Routes Requests (Online vs. Sleeping)

When a request hits the Pi, [`GatewayContext`](./gateway/routes/context.py) routes it by endpoint class and current worker state so **reads never wake the desktop** and **writes never drop or reorder**:

```mermaid
flowchart TD
    Req["Incoming Client Request on Pi"] --> Type{"Endpoint Class"}

    Type -->|"Read: /fleet, /sessions/id, /viz/*"| ReadOnline{"worker_state == online?"}
    ReadOnline -->|"Yes"| ReadUp["Proxy GET over WorkerTunnel & refresh SQLite/viz cache"]
    ReadOnline -->|"No (sleeping / waking)"| ReadCache["Serve immediately from SQLite mirror + viz_cache (appends QUEUED entries, no WoL)"]

    Type -->|"Stageable Write: /steer, /sessions, /gates/resolve, /schedules, /yolo"| WriteCheck{"online AND outbox empty?"}
    WriteCheck -->|"Yes"| Direct["Forward directly over WorkerTunnel (with X-Idempotency-Key)"]
    Direct -->|"2xx / 4xx"| DirectResp["Return upstream response & trigger fleet sync"]
    Direct -->|"502/503/504 or disconnect"| MarkSleep["Mark worker sleeping"] --> Stage
    WriteCheck -->|"No (sleeping, waking, or queued items ahead)"| Stage["Persist in SQLite Outbox (FIFO + X-Idempotency-Key)"]
    Stage --> Echo["Broadcast optimistic staged_chat / outbox_updated (QUEUED) & return 200 immediately"]
    Echo --> Wake["worker_fsm.ensure_waking() -> UDP WoL bursts"]

    Type -->|"Live-Only Git: /land, /merge-slice"| LiveOnline{"worker_state == online?"}
    LiveOnline -->|"Yes"| LiveUp["Proxy live over WorkerTunnel"]
    LiveOnline -->|"No"| LiveWake["Trigger WoL & return HTTP 503 (Desktop is waking up)"]
```

| Request Class | Endpoints | While Desktop Sleeps | Wakes Desktop? |
| :--- | :--- | :--- | :--- |
| **Cached Reads** | `GET /api/v1/fleet`, `/sessions/{id}`, `/providers`, `/repos`, `/s/{id}/viz/*` | Served in ~10–25 ms from Pi SQLite mirror + `viz_cache/` (with staged `QUEUED` chat merged in) | **No** *(unless `wake_on_app_open = true`)* |
| **Stageable Writes** | `POST /sessions/{id}/steer`, `/gates/{id}/resolve`, `/yolo`, `/archive`, `/agents`, `/schedules`, `DELETE /sessions/{id}` | Persisted to SQLite outbox with `X-Idempotency-Key`, echoed as `QUEUED`, drained FIFO on reconnect | **Yes** (WoL bursts) |
| **New Sessions** | `POST /api/v1/sessions` | Mints provisional `sess_<hex>` mirror entry + stages creation in outbox so follow-up prompts work before wake | **Yes** (WoL bursts) |
| **Live-Only Git Ops** | `POST /sessions/{id}/land`, `/merge-slice` | Returns `503` (*"Desktop is waking up — retry shortly"*) | **Yes** (WoL bursts) |

### 3. End-to-End Message Flow While Desktop Is Asleep

Here is the exact timeline when Desktop suspends to S3 and you send a chat message from your phone:

```mermaid
sequenceDiagram
    autonumber
    participant Phone as Phone / PWA
    participant Pi as Pi Gateway (Outbox + FSM + WorkerTunnel)
    participant NIC as Desktop NIC / S3 Host
    participant Desk as Desktop Server (WorkerLink + PowerManager)

    Note over Desk,Pi: Phase 1 — Desktop Enters S3 Sleep
    Desk->>Desk: PowerManager.prepare_for_sleep() arms RTC wakealarm
    Desk->>Pi: WSS frame {type "worker_sleeping", next_wake_at}
    Pi->>Pi: worker_fsm → sleeping (saves backup next_wake_at timer)
    Desk-->>NIC: systemd-logind Suspend (S3 RAM-tmpfs warm VRAM)

    Note over Phone,Pi: Phase 2 — User Sends Message While Desktop Sleeps
    Phone->>Pi: POST /api/v1/sessions/{id}/steer (text)
    Pi->>Pi: OutboxDrainer persists command + X-Idempotency-Key
    Pi-->>Phone: 200 {ok true, queued true} + WS staged_chat (QUEUED)
    Pi->>NIC: worker_fsm → waking — UDP WoL magic packet burst (3x, every 10s)

    Note over NIC,Desk: Phase 3 — Desktop Resumes & Reconnects Outbound
    NIC-->>Desk: Host wakes from S3
    Desk->>Desk: PowerManager.handle_resume() (PrepareForSleep(false) or over 20s clock-skew)
    Desk->>Desk: WorkerLinkClient.notify_resume() drops stale socket & skips backoff
    Desk->>Pi: Opens fresh WSS /internal/worker/link (X-Gateway-Token)
    Pi-->>Desk: {type "gateway_hello", since_seq}
    Pi->>Pi: worker_fsm → online → wakes OutboxDrainer & UpstreamReplicator

    Note over Pi,Phone: Phase 4 — Strict FIFO Outbox Drain & Canonical Sync
    Pi->>Desk: WSS {type "http_request", req_id, POST /steer, X-Idempotency-Key}
    Desk->>Desk: httpx.ASGITransport executes POST /steer in-process
    Desk-->>Pi: WSS {type "http_response", req_id, status 200}
    Pi->>Pi: Marks outbox command DELIVERED
    Pi-->>Phone: WS outbox_updated (DELIVERED)
    Desk-->>Pi: WSS {type "stream_frame", canonical chat_entry & agent deltas}
    Pi-->>Phone: WS live stream frames (replaces optimistic QUEUED bubble)
```

### 4. Worker Lifecycle State Machine (`WorkerLifecycleManager`)

[`gateway/worker_fsm.py`](./gateway/worker_fsm.py) tracks the Desktop across four states (`sleeping`, `waking`, `online`, `degraded`) and coalesces concurrent wake requests:

```mermaid
stateDiagram-v2
    [*] --> sleeping : Gateway boot (initial probe false)
    [*] --> online : Gateway boot (initial probe true)

    online --> sleeping : worker_sleeping frame
    online --> sleeping : 25s heartbeat timeout or WSS closed
    online --> sleeping : Upstream 502/503/504 or transport error

    sleeping --> waking : Outbox write / manual wake / scheduled next_wake_at / app_open
    degraded --> waking : New write / manual wake / app_open

    state waking {
        [*] --> send_wol : Send 3x UDP WoL burst (1.2s apart)
        send_wol --> wait_probe : Probe health every 1.5s
        wait_probe --> send_wol : Re-burst WoL every 10s
    }

    waking --> online : Desktop dials WSS /internal/worker/link (or health probe OK)
    waking --> degraded : wake_timeout_sec exceeded (default 90s)
    sleeping --> online : Desktop wakes via RTC or user & connects WSS
    degraded --> online : Desktop reconnects WSS
```

### 5. Sleep Detection: Graceful Pre-Sleep vs. Silent S3 Drop & Safe Retry

Even if the Desktop loses power or enters S3 abruptly without sending `worker_sleeping`, the Pi's heartbeat watchdog and idempotent outbox guarantee zero lost or duplicated commands:

```mermaid
sequenceDiagram
    participant Desk as Desktop (WorkerLinkClient)
    participant Pi as Pi (WorkerTunnel + OutboxDrainer)

    loop Every 8s while awake
        Desk->>Pi: ping
        Pi-->>Desk: pong
    end

    Note over Desk,Pi: Case A — Silent S3 Suspend or Network Drop
    Desk--xPi: Socket goes silent (no TCP FIN)
    Pi->>Pi: 25s heartbeat_timeout_sec expires
    Pi->>Pi: Closes dead WS, fails in-flight RPC futures, marks worker_fsm → sleeping

    Note over Desk,Pi: Case B — Drop Mid-Delivery of Outbox Command
    Pi->>Desk: http_request (X-Idempotency-Key = gw_abc123)
    Desk--xPi: Connection drops or returns 502/503/504
    Pi->>Pi: OutboxDrainer requeues command, marks sleeping, triggers WoL
    Note over Desk,Pi: On reconnect, command retries with same X-Idempotency-Key (deduplicated by Desktop)
```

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
├── gateway/                      # 2. GATEWAY — Always-On 24/7 Edge Staging & Routing Tier (Raspberry Pi / LAN)
│   ├── app.py / routes/          # Single-origin PWA + modular API/WS routes (sessions, worker, power_stream)
│   ├── store.py / outbox.py      # SQLite WAL read mirror, viz cache, FIFO idempotent command outbox
│   ├── tunnel.py / transport.py  # Outbound Desktop->Gateway WSS tunnel + unified UpstreamTransport
│   ├── replicator.py             # Live frame replication & fleet/viz cache sync
│   ├── worker_fsm.py / wol.py    # Lazy-wake lifecycle FSM + UDP WoL magic packets
│   ├── install.sh / deploy.sh    # Self-contained systemd + tailscale serve + ntfy installer & SSH deployer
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

# Run standalone client unit tests & production build
npm --prefix client test -- --run && npm --prefix client run build
```

## License

Licensed under the [MIT + No Capture License (MITNC-1.1)](./LICENSE) (`LicenseRef-MITNC-1.1`).
