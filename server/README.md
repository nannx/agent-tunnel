# `server/` — Desktop Orchestrator & Local GPU Server

Self-contained headless Linux orchestrator (`127.0.0.1:8443`, zero inbound exposure) managing isolated parallel coding-agent sessions, Git worktrees, scoped FastMCP `session_board`, multimodal media preprocessing & publishing, DST-safe cron scheduled wakeups, outbound `WorkerLinkClient`, activity-aware `PowerManager`, and optional managed local GPU inference (`agent-tunnel-llm.service`).

## 1. Wiring Local LLMs: Harness × Backend × Model

![Modular Agent and Local LLM Stack](../docs/llm-stack.png)

`server/` is completely orthogonal to any specific LLM — run cloud-only (`[llm].enabled = false`), point `[llm].base_url` at any external OpenAI-compatible host (vLLM, Ollama, remote GPU box), or wire a local 3-layer stack in `agent-tunnel.toml`:

| Layer | Options | Configuration |
| :--- | :--- | :--- |
| **Agent Harness** | `agy`, `codex`, `dsh` (DeepSeek Harness: PTC `run_code`, persistent bash, office/doc tools, optional `@playwright/mcp` & Context7 MCP), `opencode`, or custom `[agents.<id>]` ACP CLIs | `[server].agy_bin / codex_bin / dsh_bin` + `local_provider = "dsh" \| "opencode"` per model profile |
| **Inference Backend** | **Strata** (`backend = "strata"` — hybrid GPU+RAM+SSD MoE, CPU `mmproj` vision, `/v1/status` live tok/s & GPU telemetry, pre-sleep `/unload`) or **`llama.cpp`** (`backend = "llama"` — `--parallel 2` Slot 0/1 isolation via `LlamaWorkerRelay`, speculative drafting, KV `q8_0`) | Launched by `scripts/llama-server-launch.py` under `agent-tunnel-llm.service` |
| **Model Profiles** | e.g. `DeepSeek-V4.1-Flash-1214` (Strata + `dsh`), `Muse-Glimmer-1.5-30B-Uncensored` (`llama.cpp` + `opencode`), `Qwen4-35B-A3B` (`llama.cpp` + `opencode`) | `[llm].model = "<profile>"` or `agent-tunnel llm use <profile>` |

- **Automatic derivation:** Changing `[llm].model` automatically updates the local agent handle (`@deepseek`, `@glimmer`, `@qwen4`), harness (`dsh` vs. `opencode`), vision capability (`local_llm_vision`, auto-detected from `mmproj` or `strata_config` and overrideable via `vision = false`), and reasoning effort (`worker_reasoning_effort` vs. `slot0_reasoning_effort`).
- **GPU scheduling:** `LocalGpuScheduler` serializes concurrent local-GPU turns cleanly (`QUEUED` status in UI) and releases leases immediately while paused on approval gates.

## 2. Multimodal Media Pipeline (`backend/media.py`)
- **Inbound:** Pulls presigned user uploads from `[storage].lan_url` (or local fallback `<state_dir>/files/`), extracts `ffmpeg` video storyboards and `pdftoppm`/Pillow Page-1 WebP PDF thumbnails, and attaches native multimodal blocks (gated by `local_llm_vision`) or workspace paths to agent turns.
- **Outbound:** Exposes MCP `board_publish_media(source_path, caption)` and `$AGENT_TUNNEL_OUTPUT_DIR`, generates previews, uploads to `storage/` over LAN, emits `/s/{sid}/media/{mid}` links, and rewrites desktop `file:///` links so remote mobile clients never see broken local paths.

## 3. Activity-Aware Power, Sleep/Wake & Cron Schedules

![Sleep-to-Wake Message Delivery](../docs/sleep-message-flow.png)

- **Automatic sleep inhibition:** Holds `systemd-inhibit` whenever any agent is `RUNNING`/`QUEUED`, an approval gate is fresh, external OS inhibitors exist, `+1hr` Keep-Awake is active (stackable up to 24h via `POST /api/v1/power/keep-awake`), or the local KDE desktop is unlocked (`check_local_activity = true`).
- **Pre-sleep & wake:** Arms hardware RTC wakealarm for the next 5-field cron or one-shot wakeup (`backend/scheduler.py`), syncs backup wakeups to `gateway/`, notifies `gateway/` (`worker_sleeping`), and runs Strata `/unload` (`agent-tunnel-strata-presleep.service`, `strata_unload_on_sleep = true`) or RAM-tmpfs VRAM preserve (`/run/nvidia-vram`) for `llama.cpp`.

## 4. Centralized Mutable State (`[server].state_dir`)
Precedence: `AGENT_TUNNEL_HOME` env → `[server].state_dir` in `agent-tunnel.toml` (recommended: `"~/.local/state/agent-tunnel"`) → `<repo>/.state` (dev/test fallback). Migrate existing state safely with SQLite path rewriting:

```bash
agent-tunnel migrate-state ~/.local/state/agent-tunnel --archive-old
```

## Deploy & Operations
```bash
# Deploy local server (+ optional local LLM companion service)
./server/deploy.sh --enable-service --with-local-llm

# Optional media preprocessing tools (video storyboards & PDF Page-1 thumbnails)
sudo apt install ffmpeg poppler-utils

# Optional headless browser MCP for @deepseek
agent-tunnel setup-browser-mcp

# Live 4-tier health, LLM tok/s, Vision & toolchain check
agent-tunnel doctor
agent-tunnel llm list

# Host OS sleep/wake setup (Strata pre-sleep unload, RAM-tmpfs VRAM, WoWLAN, Polkit suspend, RTC wakealarm)
sudo ./server/scripts/enable_sleep_wake.sh

# Optional: file-backed OAuth for Antigravity (agy) after unattended reboots before desktop login
DBUS_SESSION_BUS_ADDRESS=unix:path=/nonexistent agy login --no-browser

# Push standalone server/ to another Linux host
./server/deploy.sh --ssh user@gpu-box --enable-service
```
