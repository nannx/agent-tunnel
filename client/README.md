# `client/` — Mobile/Web PWA Client Component

Self-contained React + TypeScript + Vite + Tailwind mobile-first PWA featuring real-time WebSocket `Chat`, Git-versioned `Visualize` pane, offline Service Worker shell caching (`public/sw.js` v4 with `no-cache` shell navigation), and seamless 24/7 `gateway/` staging (plus direct-mode fallback).

## Key UI Features
- **Live `Chat` + `Visualize` Workspace:** Real-time streaming with optimistic staged prompts while the desktop sleeps, approval gate actions, and versioned HTML visualizations with Light/Dark theme sync.
- **Schedule Management (`ScheduleModal.tsx`):** Create and manage recurring 5-field cron schedules (`Daily`, `Weekdays`, `Hourly`, custom cron) or one-shot wakeups, inspect fire history, run now, or cancel from Home, Workspace, or Chat.
- **Stackable `+1hr` Keep-Awake (`WorkerStatusControls.tsx`):** Compact mobile & desktop header pill (`+1hr` → `⏱ 2h · +1hr | ✕`) that cumulatively extends desktop keep-awake holds up to 24h with live countdown and 1-tap release.
- **Recency-Ordered Session Fleet (`sessionOrder.ts`):** Defensively sorts sessions newest → most stale across both live and cached gateway snapshots.

## Isolation & Deployment Modes
1. **Served by `gateway/` (recommended 24/7 mode):** Leave `[client].server_url = ""` in `agent-tunnel.toml`. `./gateway/deploy.sh --build-client` serves `client/dist/` directly from the always-on gateway.
2. **Bundled with `server/` (direct mode):** Leave `[client].server_url = ""`. `server/` serves `client/dist/` directly.
3. **Standalone (different host/origin):** Set `[client].server_url` and `[client].public_url` in `agent-tunnel.toml`. `server/` and `gateway/` automatically allow CORS from `client.public_url`, and `client/deploy.sh` writes `runtime-config.json` into `dist/`.

## Build & Deploy
```bash
./client/deploy.sh
# Or push built static bundle to a remote static host:
./client/deploy.sh --target user@webhost:/var/www/agent-tunnel
```
