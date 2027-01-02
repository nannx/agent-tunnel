# `client/` — Mobile & Desktop PWA Client

Self-contained React + TypeScript + Vite + Tailwind mobile-first PWA featuring real-time WebSocket `Chat`, Git-versioned `Visualize` pane, direct-to-Storage multimodal uploads, inline PDF/media previews, offline Service Worker shell caching (`public/sw.js`, bypassing dynamic `/api/`, `/viz`, and `/media/` streams), and seamless 24/7 `gateway/` staging.

## Key UI Features

![Full Lifecycle of a Message](../docs/message-lifecycle.png)

- **Live `Chat` + `Visualize` Workspace:** Real-time streaming with optimistic `Queued` staged prompts while the desktop sleeps, click-to-expand smart `ToolGroupCard` & `LiveThinkingCard`, approval gate actions, scroll-position preservation with a floating jump-to-bottom control, and versioned HTML visualizations with native Light/Dark theme sync.
- **Multimodal Media & Inline PDF Viewer (`MediaCards.tsx`, `mediaUpload.ts`):** Attach images, videos, audio, PDFs, and files via picker, drag-and-drop, or clipboard paste. Uploads stream directly to `storage/` using HMAC presigned URLs (single PUT or resumable chunked parts) with progress bars; renders inline WebP/Page-1 PDF thumbnails, full-screen PDF/image lightbox, and HTTP 206 video/audio playback.
- **Schedule Management (`ScheduleModal.tsx`):** Create and manage recurring 5-field cron schedules (`Daily`, `Weekdays`, `Hourly`, custom cron) or one-shot wakeups, inspect fire history, run now, or cancel from Home, Workspace, or Chat.
- **Stackable `+1hr` Keep-Awake (`WorkerStatusControls.tsx`):** Compact header pill (`+1hr` → `⏱ 2h · +1hr | ✕`) that cumulatively extends desktop keep-awake holds up to 24h with live countdown and 1-tap release.
- **Provider Quota & Local GPU Dashboard (`ProviderQuotaDashboard.tsx`):** Displays cloud provider quotas alongside live local GPU telemetry (active model, context window, `Vision` badge, live Strata `tok/s`, and slot utilization).
- **Recency-Ordered Session Fleet (`sessionOrder.ts`):** Sorts sessions newest → most stale across live and cached gateway snapshots.

## Deployment Modes
1. **Served by `gateway/` (recommended 24/7 mode):** Leave `[client].server_url = ""` in `agent-tunnel.toml`. `./gateway/deploy.sh --build-client` serves `client/dist/` directly from the always-on gateway.
2. **Bundled with `server/` (direct mode):** Leave `[client].server_url = ""`. `server/` serves `client/dist/` directly.
3. **Standalone (separate static host/origin):** Set `[client].server_url` and `[client].public_url` in `agent-tunnel.toml`. `server/` and `gateway/` allow CORS from `client.public_url`, and `client/deploy.sh` writes `runtime-config.json` into `dist/`.

## Build, Test & Deploy
```bash
npm --prefix client test -- --run
./client/deploy.sh
# Or push built static bundle to a remote static host:
./client/deploy.sh --target user@webhost:/var/www/agent-tunnel
```
