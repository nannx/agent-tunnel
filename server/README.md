# `server/` — Agent-Tunnel Orchestrator Server

Self-contained headless Linux server managing multi-session coding agents (`agy`, `codex`, `opencode`), Git worktrees, scoped FastMCP `session_board`, scheduled wakeups, and `PowerManager` sleep-on-idle / RTC wakealarm hooks.

## Isolation & Configuration
- Has its own `pyproject.toml` and can be copied to any Linux host independently of `gateway/` and `client/`.
- **Orthogonal to `llama.cpp`:** Connects to *any* optional external OpenAI-compatible endpoint (`llama.cpp`, `vLLM`, `Ollama`, remote GPU server) via `[llm]` in `agent-tunnel.toml`—or runs with zero LLM dependency (`[llm].enabled = false`) using deterministic Pass 1 UI & cloud agents.
- Reads centralized `../agent-tunnel.toml` (or `./agent-tunnel.toml` / `$AGENT_TUNNEL_CONFIG`) with `.env` and `AGENT_TUNNEL_*` environment variables taking precedence.
- Runs either **bundled** (serving `../client/dist` when present) or **headless API-only** (with strict `allowed_cors_origins` when `client/` is deployed on another host).

## Deploy
```bash
# Local (monorepo or standalone)
./server/deploy.sh

# Push standalone server/ to another Linux host
./server/deploy.sh --ssh user@gpu-box --enable-service

# Host OS power setup (RAM-tmpfs VRAM preserve, WoWLAN, Polkit suspend, RTC wakealarm)
sudo ./server/scripts/enable_sleep_wake.sh
```
