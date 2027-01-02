# agent-tunnel

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](./LICENSE)

Native Linux (`systemd`, zero Docker) **4-tier** headless agent orchestration platform connecting your phone or browser over **Tailscale** through an always-on **Edge Gateway** (`gateway/`) and optional **Media Storage Tier** (`storage/`) to isolated parallel coding-agent sessions on a sleep-on-idle GPU workstation (`server/`).

Run **Antigravity (`agy`)**, **Codex**, local GPU models (**DeepSeek-V4.1-Flash** via **Strata + `dsh`**, **Qwen4 / Muse-Glimmer** via **`llama.cpp` + `opencode`**), or custom `[agents.*]` ACP CLIs — with 24/7 mobile UX, automatic Wake-on-LAN / sleep-on-idle, multimodal media I/O, and live `Chat` + Git-versioned `Visualize` workspaces.

---

## 1. Overall Architecture

`agent-tunnel` splits into **4 self-contained tiers** wired together by a single [`agent-tunnel.toml`](./agent-tunnel.example.toml). Each tier can run on its own machine (or collapse onto fewer hosts when not needed):

![agent-tunnel 4-Tier Architecture](./docs/architecture.png)

| Tier | Component | Role | Where It Runs |
| :--- | :--- | :--- | :--- |
| **1. Client** | [`client/`](./client/README.md) | Mobile-first React PWA (`Chat`, Git-versioned `Visualize`, inline PDF/media cards, schedules, `+1hr` Keep-Awake, Quota Dashboard) | Served by `gateway/` (recommended), `server/`, or standalone |
| **2. Edge Gateway** | [`gateway/`](./gateway/README.md) | Always-on 24/7 control plane: serves cached reads while desktop sleeps, stages writes in a durable FIFO outbox, wakes desktop via WoL, mints media presign URLs, hosts `ntfy` push | Low-power 24/7 LAN host (e.g. Raspberry Pi) behind `tailscale serve` (**Rust** `5.1 MiB` binary / ~7.5 MiB RAM, or **Python** fallback) |
| **3. Media Storage** | [`storage/`](./storage/README.md) | Optional 24/7 object store for images, videos, audio, PDFs, and files — keeps large binaries off the Pi and streams directly via HTTP `206 Range` even while desktop sleeps | Always-on LAN Linux host with disk space (**Rust** ~1.7 MiB binary / ~5 MiB RAM) |
| **4. Desktop Server** | [`server/`](./server/README.md) | Loopback-only (`127.0.0.1:8443`, zero inbound exposure) compute orchestrator dialing outbound to `gateway/`. Runs agent harnesses, Git worktrees, MCP `session_board`, media preprocessing, cron scheduler, `PowerManager`, and optional local GPU inference | Sleep-on-idle Linux GPU workstation |

---

## 2. Full Lifecycle of a Message (Client → Server → Client)

Whether your GPU desktop is awake or suspended in S3 sleep, using `agent-tunnel` from your phone or browser looks identical:

![Full Lifecycle of a Message](./docs/message-lifecycle.png)

1. **You send a prompt (or create a session / approve a gate):** The PWA sends the request to `gateway/` with a client-generated `X-Idempotency-Key`.
2. **Awake vs. Asleep routing:** If the desktop's outbound `WorkerTunnel` is connected, `gateway/` proxies immediately. If the desktop is asleep, `gateway/` stages the command durably in SQLite, shows a `Queued · waking PC…` bubble right away, sends Wake-on-LAN magic packets, and drains queued commands FIFO once the desktop reconnects.
3. **Isolated execution on Desktop:** `server/` checks worktree/path leases, acquires the local GPU scheduler lease (if targeting a local model), passes any attached media and the session-scoped FastMCP `session_board` endpoint, and drives the target agent.
4. **Live updates & notifications:** Ephemeral live frames (`agent_status`, `text_delta`) and durable events (`tool_step`, `agent_message`, `diff`, `media`, `visualize_updated`, `approval_gate`) replicate back to `gateway/`, update the Pi's SQLite mirror + `viz_cache/`, stream live to all connected browsers, and trigger an `ntfy` push notification on completion or approval gates.

---

## 3. Sleep / Wake Internals & Gateway as Control Plane

The key design principle is separating the **24/7 control plane (`gateway/`)** from the **sleep-on-idle compute plane (`server/`)**:

### Gateway Control Plane & Outbound `WorkerTunnel`
- **Zero inbound exposure on Desktop:** `server/` binds strictly to `127.0.0.1:8443` and dials **outbound** to `gateway/` over a single authenticated Tailscale WebSocket (`WSS /internal/worker/link`, governed by [`protocol/worker_tunnel.json`](./protocol/worker_tunnel.json)).
- **Lazy-Wake by default (`wake_on_app_open = false`):** Opening the app to read past chats, inspect `Visualize` pages, or check fleet/power status never wakes your desktop.

![Outbound WorkerTunnel and Sleep-Aware Request Routing](./docs/worker-tunnel.png)

| Request Class | Endpoints | While Desktop Sleeps | Wakes Desktop? |
| :--- | :--- | :--- | :--- |
| **Cached Reads** | `GET /api/v1/fleet`, `/sessions/{id}`, `/providers`, `/repos`, `/quotas`, `/power/status`, `/s/{id}/viz/*` | Served in milliseconds from `gateway.db` + `viz_cache/` (with queued chat merged in) | **No** *(unless `wake_on_app_open = true`)* |
| **Stageable Writes** | `POST /sessions/{id}/steer`, `/gates/{id}/resolve`, `/yolo`, `/archive`, `/agents`, `/schedules`, `DELETE /sessions/{id}` | Persisted to SQLite FIFO outbox with `X-Idempotency-Key`, echoed as `Queued`, drained on reconnect | **Yes** (WoL) |
| **New Sessions** | `POST /api/v1/sessions` | Mints provisional `sess_<hex>` mirror entry + stages creation so follow-up prompts work immediately | **Yes** (WoL) |
| **Live-Only Ops** | `POST /sessions/{id}/land`, `/merge-slice`, `/power/keep-awake`, `/preview/{id}/*` | Returns `503` (*"Desktop is waking up — retry shortly"*) | **Yes** (WoL) |

- **Sleep-to-Wake Delivery & Lifecycle FSM (`WorkerLifecycleManager`):** Coalesces concurrent wake triggers across `online`, `sleeping`, `waking`, and `degraded` states, detects silent half-open S3 drops via `8s` pings / `25s` watchdog, and triggers backup scheduled wakeups if the desktop misses an RTC alarm.

![End-to-End Message Flow While Desktop Sleeps](./docs/sleep-message-flow.png)

![Worker Lifecycle FSM and Sleep Watchdog](./docs/worker-lifecycle.png)

### Desktop `PowerManager` (Activity-Aware S3 Sleep & GPU Hygiene)
- **Automatic sleep inhibition:** `server/` holds a `systemd-inhibit` lock whenever any agent is `RUNNING`/`QUEUED`, an approval gate is fresh, an external OS inhibitor is active, the user stacks **`+1hr` Keep-Awake** (up to 24h), or the local desktop session is unlocked (`check_local_activity = true`).
- **Scheduled wakeups:** Recurring 5-field cron or one-shot timers (`backend/scheduler.py`) program the workstation's hardware **RTC wakealarm** before suspend and sync a backup WoL schedule to `gateway/`.
- **Safe GPU suspend/resume:**
  - **Strata backend (`strata_unload_on_sleep = true`):** `agent-tunnel-strata-presleep.service` cleanly calls `/unload` before S3 suspend to release hybrid VRAM + RAM expert caches (preventing OOM/swap thrash), reloading lazily on demand after wake.
  - **`llama.cpp` backend:** Optionally preserves VRAM in RAM-backed tmpfs (`/run/nvidia-vram`) for instant-warm resume.

### Edge Gateway Performance (Rust vs. Python on Raspberry Pi 5)
Flip between the compiled **Rust** (`5.1 MiB` binary, ~7.5 MiB RAM) and **Python** gateway runtimes with a single config key (`[gateway].runtime = "rust" | "python"`), sharing the same `gateway.db` and `viz_cache/`:

![Rust vs. Python Gateway Benchmarks on Raspberry Pi 5](./docs/gateway-benchmarks.png)

---

## 4. How Media Works (Inbound, Outbound & 4-Tier Protocol)

Large images, videos, audio clips, PDFs, and files **never pass through the Raspberry Pi Gateway or the `WorkerTunnel` WebSocket**. Instead, all 4 tiers share a single HMAC-SHA256 presign contract ([`protocol/storage_presign.json`](./protocol/storage_presign.json)):

![4-Tier Multimodal Media Protocol](./docs/media-protocol.png)

- **Inbound (Client → Gateway → Storage → Server):**
  1. Client asks `gateway/` for a presigned upload URL (`POST /api/v1/sessions/{id}/media/presign`).
  2. Client streams the file directly to `storage/` over Tailscale HTTPS (single PUT or resumable chunked upload with SHA-256 verification).
  3. Client sends the chat prompt referencing only lightweight `attachments: [{media_id, filename, size_bytes, sha256}]`. Because the bytes already live on 24/7 `storage/`, you can attach photos/videos/PDFs even while the desktop is asleep.
  4. When `server/` executes the turn, it fetches the file over fast LAN (`[storage].lan_url`), runs preprocessing (`ffmpeg` video storyboard frames, `pdftoppm` + Pillow Page-1 WebP thumbnail for PDFs), and passes native multimodal blocks (gated by `local_llm_vision`) or workspace paths to the agent.
- **Outbound (Server → Storage → Gateway → Client):**
  1. Agents publish generated plots, screenshots, videos, audio, or PDFs via MCP `board_publish_media(source_path, caption)` (or `$AGENT_TUNNEL_OUTPUT_DIR`). `server/` also rewrites accidental desktop `file:///` links so remote mobile browsers never see broken local paths.
  2. `server/` generates thumbnails/posters, uploads them to `storage/` over LAN, and records a `media` chat entry with stable `/s/{sid}/media/{mid}` links (embeddable in both `Chat` and `Visualize`).
  3. `gateway/` serves `/s/{sid}/media/{mid}` as an HTTP `307` redirect to a freshly signed `storage/` URL supporting HTTP `206 Range` video/audio scrubbing and inline PDF previews (`disp=inline`) — remaining viewable 24/7 even after the desktop suspends.
- **Optional fallback:** If `[storage].enabled = false`, `server/` stores and serves media directly under `<state_dir>/files/`.

---

## 5. Backend Server & Local LLM Stack (Harness × Backend × Model)

`server/` is an agent orchestrator that is **completely orthogonal to any specific LLM**: you can run cloud-only (`[llm].enabled = false` with `agy` / `codex`), connect any external OpenAI-compatible endpoint (vLLM, Ollama, remote GPU box), or run managed local GPU inference via `agent-tunnel-llm.service` (`scripts/llama-server-launch.py`).

Local GPU setups compose **3 clean layers** configured in `agent-tunnel.toml`:

![Modular Agent and Local LLM Stack](./docs/llm-stack.png)

### How Wiring Works in `agent-tunnel.toml`
- **One active profile drives everything:** Set `[llm].model = "<profile>"` (or run `agent-tunnel llm use <profile>`). `server/` automatically derives:
  - **Backend command (`scripts/llama-server-launch.py`):** Launches `strata serve --profile <strata-*.json>` (`backend = "strata"`) or `llama-server ...` (`backend = "llama"`).
  - **Agent harness & chat handle:** Routes to `dsh` (`local_provider = "dsh"`, e.g. `@deepseek`) or `opencode` (`local_provider = "opencode"`, e.g. `@qwen4`, `@glimmer`).
  - **Vision auto-detection (`local_llm_vision`):** Inspects `mmproj` or `strata_config` (`dsv41_mmproj` / `--mmproj`) automatically (overrideable with `vision = false`).
  - **Slot strategy:** On single-slot Strata (`slot_isolation = false`), `slot0_reasoning_effort = "none"` keeps background UI helpers fast while `worker_reasoning_effort = "high"` drives interactive turns. On dual-slot `llama.cpp` (`slot_isolation = true`), `LlamaWorkerRelay` pins worker traffic to Slot 1+ while keeping Slot 0 free for UI helpers.
- **Centralized mutable state:** Precedence is `AGENT_TUNNEL_HOME` env → `[server].state_dir` (e.g. `"~/.local/state/agent-tunnel"`) → `<repo>/.state` (dev/test fallback). Move existing state out of the repo anytime with `agent-tunnel migrate-state ~/.local/state/agent-tunnel --archive-old`.

---

## Repository Layout & Component Docs

- [`agent-tunnel.example.toml`](./agent-tunnel.example.toml) — Centralized config template for all 4 tiers (`config/loader.py` is zero-dependency stdlib Python 3.11+).
- [`protocol/worker_tunnel.json`](./protocol/worker_tunnel.json) & [`protocol/storage_presign.json`](./protocol/storage_presign.json) — Canonical wire & HMAC contracts with golden fixtures shared by Python and Rust.
- [`server/README.md`](./server/README.md) — Desktop orchestrator, local LLM wiring, media pipeline, sleep/wake setup, and state migration.
- [`gateway/README.md`](./gateway/README.md) — 24/7 Edge Gateway (Rust vs. Python 1-flag switch, Raspberry Pi 5 benchmarks, WoL, presign minting).
- [`storage/README.md`](./storage/README.md) — Standalone Rust media storage tier (chunked uploads, HTTP 206 streaming, disk GC).
- [`client/README.md`](./client/README.md) — Mobile/web PWA (Chat, Visualize, MediaCards/PDF Lightbox, Schedules, Keep-Awake, standalone deployment).

---

## Quick Start

```bash
cp agent-tunnel.example.toml agent-tunnel.toml
# Edit agent-tunnel.toml for your server, gateway, optional storage, and [llm] profile

# Optional desktop OS tools for video storyboards & PDF Page-1 WebP previews:
sudo apt install ffmpeg poppler-utils

# Deploy all enabled tiers (or deploy each tier independently):
./scripts/agent-tunnel-ctl.sh deploy all
#   ./client/deploy.sh
#   ./server/deploy.sh --enable-service --with-local-llm
#   ./gateway/deploy.sh --runtime rust   # or --runtime python
#   ./storage/deploy.sh                  # when [storage].enabled = true

# Optional desktop sleep/wake + headless browser MCP for @deepseek:
sudo ./server/scripts/enable_sleep_wake.sh
agent-tunnel setup-browser-mcp

# Verify all 4 tiers (server, LLM tok/s & vision, gateway, storage, tools, sleep):
agent-tunnel doctor
```

## Verification & Tests

```bash
cargo test --manifest-path gateway/rust/Cargo.toml
cargo test --manifest-path storage/Cargo.toml
uv run pytest -v
npm --prefix client test -- --run && npm --prefix client run build
agent-tunnel doctor
```

## License

Licensed under the [MIT + No Capture License (MITNC-1.1)](./LICENSE) (`LicenseRef-MITNC-1.1`).
