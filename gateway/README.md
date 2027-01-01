# `gateway/` — 24/7 Edge Staging & Routing Tier

Always-on edge staging tier designed to run 24/7 on a low-power LAN host (e.g., Raspberry Pi) behind `tailscale serve`. Hides desktop S3 sleep/wake latency completely from mobile/web clients.

Supports **two interchangeable runtimes** behind a 1-flag switch (`[gateway].runtime = "rust" | "python"` in `agent-tunnel.toml`), sharing the exact same SQLite WAL database (`gateway.db`), `viz_cache/`, and wire contract ([`../protocol/worker_tunnel.json`](../protocol/worker_tunnel.json)):

- **Rust (`gateway/rust/`, recommended for Pi):** Single `5.1 MiB` ARM64 binary (`axum` + `tokio` + dedicated SQLite WAL actor + `rustls`), ~7.5 MiB PSS, ~3.9 MiB heap, `4.4 ms` cold start, zero Python runtime dependencies on the Pi.
- **Python (`gateway/*.py`, fallback):** FastAPI/Uvicorn reference implementation, automatically installed into `.venv` when `runtime = "python"`.

## Features
- **Single-Origin 24/7 Frontend + API + WebSocket:** Serves built `client/dist/` (with `Cache-Control: no-cache` on PWA shell entrypoints) alongside `/api/v1/*`, `WS /api/v1/stream`, `/s/{id}/viz/*`, `/preview/{id}/*`, and backwards-compatible `/wake` routes.
- **Lazy-Wake Default (`wake_on_app_open = false`):** Browsing fleet status, chat history, approval gates, power status, and cached Visualize pages serves in milliseconds from SQLite WAL mirror + disk `viz_cache/` without waking the GPU desktop.
- **Durable FIFO Command Outbox:** Mutations (`create_session`, `steer`, `resolve_gate`, `yolo`, `schedules`, etc.) are persisted immediately with `X-Idempotency-Key` (and Gateway-minted `sess_<hex>` IDs), echoed to connected clients as `Queued`, and drained strictly FIFO once the desktop resumes.
- **Outbound Worker Tunnel (`WSS /internal/worker/link`):** Desktop connects *outbound* to the Gateway over Tailscale WSS with active heartbeat watchdog (detects silent half-open S3 drops) — keeping the desktop 100% private behind `127.0.0.1` with zero inbound ACL rules needed.
- **Built-in Wake-on-LAN:** Emits coalesced 102-byte UDP magic packets (`6× 0xFF + 16× MAC`) over ports 9 and 7, plus backup scheduled wakeups.
- **Zero-Drift Protocol Contract:** `gateway/rust/build.rs` generates wire constants from `protocol/worker_tunnel.json` at compile time, and both `cargo test` and `pytest` round-trip all 7 golden fixtures plus a cross-process Python `WorkerLinkClient` ↔ Rust binary E2E test.

## Deploy
```bash
# Deploy gateway/ (+ built client/dist) using [gateway].runtime in agent-tunnel.toml
./gateway/deploy.sh --build-client

# Explicitly choose Rust (cross-compiles ARM64 via zig cc or aarch64-linux-gnu-gcc) or Python fallback
./gateway/deploy.sh --runtime rust
./gateway/deploy.sh --runtime python

# Or install directly on the gateway host
./gateway/deploy.sh --local --config /path/to/agent-tunnel.toml
```

## Test
```bash
cargo build --manifest-path gateway/rust/Cargo.toml
cargo test --manifest-path gateway/rust/Cargo.toml
PYTHONPATH=. pytest gateway/tests/ -v
```
