# `gateway/` — 24/7 Edge Staging & Routing Tier

Always-on lightweight FastAPI staging tier designed to run 24/7 on a low-power LAN host (e.g., Raspberry Pi) behind `tailscale serve`. Hides desktop S3 sleep/wake latency completely from mobile/web clients.

## Features
- **Single-Origin 24/7 Frontend + API + WebSocket:** Serves built `client/dist/` alongside `/api/v1/*`, `WS /api/v1/stream`, `/s/{id}/viz/*`, `/preview/*`, and backwards-compatible `/wake` routes.
- **Lazy-Wake Default (`wake_on_app_open = false`):** Browsing fleet status, chat history, approval gates, and cached Visualize pages serves in ~10–25 ms from SQLite WAL mirror + disk `viz_cache/` without waking the GPU desktop.
- **Durable FIFO Command Outbox:** Mutations (`create_session`, `steer`, `resolve_gate`, `yolo`, `schedules`, etc.) are persisted immediately with `X-Idempotency-Key` (and Gateway-minted `sess_<hex>` IDs), echoed to connected clients as `Queued`, and drained strictly FIFO once the desktop resumes.
- **Outbound Worker Tunnel (`WSS /internal/worker/link`):** Desktop connects *outbound* to the Gateway over Tailscale WSS with active heartbeat watchdog (detects silent half-open S3 drops) — keeping the desktop 100% private behind `127.0.0.1` with zero inbound ACL rules needed.
- **Built-in Wake-on-LAN (`gateway/wol.py`):** Emits coalesced 102-byte UDP magic packets (`6× 0xFF + 16× MAC`) over ports 9 and 7, plus backup scheduled wakeups.

## Deploy
```bash
# Deploy gateway/ (+ built client/dist) over SSH to [gateway].ssh_target in agent-tunnel.toml
./gateway/deploy.sh --build-client

# Or install directly on the gateway host
./gateway/deploy.sh --local --config /path/to/agent-tunnel.toml
```
