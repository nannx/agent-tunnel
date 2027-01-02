# `gateway/` — 24/7 Edge Control Plane & Staging Tier

Always-on control plane designed to run 24/7 on a low-power LAN host (e.g. Raspberry Pi) behind `tailscale serve`. Completely hides desktop S3 sleep/wake latency from mobile/web clients while keeping the GPU desktop 100% private on `127.0.0.1`.

Supports **two interchangeable runtimes** behind a 1-flag switch (`[gateway].runtime = "rust" | "python"` in `agent-tunnel.toml`), sharing the exact same SQLite WAL database (`gateway.db`), `viz_cache/`, and wire contracts ([`../protocol/worker_tunnel.json`](../protocol/worker_tunnel.json) and [`../protocol/storage_presign.json`](../protocol/storage_presign.json)):

- **Rust (`gateway/rust/`, recommended):** Single `5.1 MiB` ARM64 binary (`axum` + `tokio` + dedicated SQLite WAL actor + `rustls`), ~7.5 MiB PSS, `4.4 ms` cold start, zero Python runtime dependencies.
- **Python (`gateway/*.py`, fallback):** FastAPI/Uvicorn reference implementation installed into `.venv` when `runtime = "python"`.

## Control Plane Responsibilities

![Outbound WorkerTunnel and Sleep-Aware Request Routing](../docs/worker-tunnel.png)

![Worker Lifecycle FSM and Watchdog](../docs/worker-lifecycle.png)

- **Single-Origin 24/7 Frontend + API + WebSocket:** Serves `client/dist/` alongside `/api/v1/*`, `WS /api/v1/stream`, `/s/{id}/viz/*`, `/s/{id}/media/*`, `/preview/{id}/*`, optional self-hosted `ntfy`, and `/wake`.
- **Lazy-Wake Read Mirror (`wake_on_app_open = false`):** Serves fleet status, chat history, approval gates, power status, and cached `Visualize` pages in milliseconds from SQLite WAL + `viz_cache/` **without waking the desktop**.
- **Durable FIFO Command Outbox & WoL:** Stages mutations (`create_session` with gateway-minted `sess_<hex>`, `steer`, `resolve_gate`, `yolo`, `schedules`, etc.) with `X-Idempotency-Key`, echoes `Queued` immediately to clients, fires coalesced 102-byte UDP Wake-on-LAN magic packets (ports 9 & 7), and drains strictly FIFO on reconnect.
- **Outbound `WorkerTunnel` (`WSS /internal/worker/link`):** Accepts the desktop's outbound authenticated WebSocket with `8s` ping / `25s` silent-drop watchdog (`WorkerLifecycleManager`).
- **Zero-Byte Media Presign & Hydration:** Mints HMAC-SHA256 upload presigns (`POST /api/v1/sessions/{id}/media/presign`), hydrates signed download URLs on cached reads, and redirects `/s/{sid}/media/{mid}` (`307`) directly to `storage/` — zero media bytes ever traverse the Pi.

## Raspberry Pi 5 Benchmarks (Rust vs. Python)

![Rust vs. Python Gateway Benchmarks on Raspberry Pi 5](../docs/gateway-benchmarks.png)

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

## Deploy
```bash
# Deploy gateway/ (+ built client/dist) using [gateway].runtime in agent-tunnel.toml
./gateway/deploy.sh --build-client

# Flip runtime with 1 flag (cross-compiles ARM64 via zig cc or aarch64-linux-gnu-gcc)
./gateway/deploy.sh --runtime rust
./gateway/deploy.sh --runtime python

# Or install directly on the gateway host
./gateway/deploy.sh --local --config /path/to/agent-tunnel.toml
```

## Test
```bash
cargo test --manifest-path gateway/rust/Cargo.toml
PYTHONPATH=. pytest gateway/tests/ -v
```
