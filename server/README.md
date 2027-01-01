# `server/` — Agent-Tunnel Orchestrator Server

Self-contained headless Linux server managing multi-session coding agents (`agy`, `codex`, `opencode`, and custom `[agents.*]` ACP CLIs), Git worktrees, scoped FastMCP `session_board`, DST-safe cron scheduled wakeups, outbound `WorkerLinkClient`, and activity-aware `PowerManager` sleep-on-idle / RTC wakealarm hooks.

## Key Capabilities & Isolation
- **Standalone Package:** Has its own `pyproject.toml` and can be copied to any Linux host independently of `gateway/` and `client/`.
- **Orthogonal to `llama.cpp`:** Connects to *any* optional external OpenAI-compatible endpoint (`llama.cpp`, `vLLM`, `Ollama`, remote GPU server) via `[llm]` in `agent-tunnel.toml`—or runs with zero LLM dependency (`[llm].enabled = false`) using deterministic Pass 1 UI & cloud agents.
- **Activity-Aware Power & Stackable Keep-Awake:** Active `RUNNING`/`QUEUED` agents, fresh approval gates, external OS sleep inhibitors, and unlocked local KDE desktops (`check_local_activity = true`) automatically inhibit auto-sleep. `POST /api/v1/power/keep-awake` supports cumulative `extend=true` stacking (up to 24h cap).
- **DST-Safe Cron Scheduled Wakeups:** `backend/scheduler.py` supports 5-field cron expressions (`0 8 * * 1-5`, `@daily`, `@weekdays`, `*/15 * * * *`), one-shot timers, zero-drift DST transitions, and hardware RTC + Gateway backup wake sync.
- **Outbound WorkerLink:** Dials outbound to `gateway/` over `WSS /internal/worker/link` conforming to [`../protocol/worker_tunnel.json`](../protocol/worker_tunnel.json), keeping the workstation loopback-only (`127.0.0.1:8443`).
- Reads centralized `../agent-tunnel.toml` (or `./agent-tunnel.toml` / `$AGENT_TUNNEL_CONFIG`) with `.env` and `AGENT_TUNNEL_*` environment variables taking precedence.

## Deploy
```bash
# Local (monorepo or standalone)
./server/deploy.sh

# Push standalone server/ to another Linux host
./server/deploy.sh --ssh user@gpu-box --enable-service

# Host OS power setup (RAM-tmpfs VRAM preserve, WoWLAN, Polkit suspend, RTC wakealarm)
sudo ./server/scripts/enable_sleep_wake.sh
```
