# `server/` — Agent-Tunnel Orchestrator Server

Self-contained headless Linux server managing multi-session coding agents (`agy`, `codex`, `dsh` for Strata/DeepSeek, `opencode` for `llama.cpp`, and custom `[agents.*]` ACP CLIs), Git worktrees, scoped FastMCP `session_board`, multimodal media preprocessing & publishing, DST-safe cron scheduled wakeups, outbound `WorkerLinkClient`, and activity-aware `PowerManager` sleep-on-idle / Strata pre-sleep unload / RTC wakealarm hooks.

## Key Capabilities & Isolation
- **Standalone Package:** Has its own `pyproject.toml` (with `[imaging]` Pillow extra) and can be copied to any Linux host independently of `gateway/`, `storage/`, and `client/`.
- **Orthogonal Local / External LLM (`Strata`, `llama.cpp`, vLLM, Ollama):** Connects to *any* optional OpenAI-compatible endpoint via `[llm]` in `agent-tunnel.toml`—or runs with zero LLM dependency (`[llm].enabled = false`). Supports automatic `mmproj` vision detection from Strata configs, live `/v1/status` tok/s telemetry, and optional `@playwright/mcp` browser tools for `@deepseek`.
- **Multimodal Media Pipeline (`backend/media.py`):** Handles Storage-tier presigned transfers, video storyboard extraction (`ffmpeg`), PDF Page-1 WebP thumbnails (`pdftoppm` + `ffmpeg`/Pillow), `board_publish_media`, and server-side `file:///` link rewriting so remote mobile clients never see broken local paths.
- **Activity-Aware Power & Stackable Keep-Awake:** Active `RUNNING`/`QUEUED` agents, fresh approval gates, external OS sleep inhibitors, and unlocked local KDE desktops (`check_local_activity = true`) automatically inhibit auto-sleep. `POST /api/v1/power/keep-awake` supports cumulative `extend=true` stacking (up to 24h cap).
- **DST-Safe Cron Scheduled Wakeups:** `backend/scheduler.py` supports 5-field cron expressions (`0 8 * * 1-5`, `@daily`, `@weekdays`, `*/15 * * * *`), one-shot timers, zero-drift DST transitions, and hardware RTC + Gateway backup wake sync.
- **Outbound WorkerLink:** Dials outbound to `gateway/` over `WSS /internal/worker/link` conforming to [`../protocol/worker_tunnel.json`](../protocol/worker_tunnel.json), keeping the workstation loopback-only (`127.0.0.1:8443`).
- Reads centralized `../agent-tunnel.toml` (or `./agent-tunnel.toml` / `$AGENT_TUNNEL_CONFIG`) with `.env` and `AGENT_TUNNEL_*` environment variables taking precedence.

## Deploy
```bash
# Local (monorepo or standalone)
./server/deploy.sh --enable-service --with-local-llm

# Optional media preprocessing tools (video storyboards & PDF thumbnails)
sudo apt install ffmpeg poppler-utils

# Optional headless browser MCP for @deepseek
agent-tunnel setup-browser-mcp

# Live health & telemetry verification
agent-tunnel doctor

# Migrate mutable state out of git repo to XDG (~/.local/state/agent-tunnel)
agent-tunnel migrate-state ~/.local/state/agent-tunnel --archive-old

# Push standalone server/ to another Linux host
./server/deploy.sh --ssh user@gpu-box --enable-service

# Host OS power setup (RAM-tmpfs VRAM preserve, WoWLAN, Polkit suspend, RTC wakealarm)
sudo ./server/scripts/enable_sleep_wake.sh
```
