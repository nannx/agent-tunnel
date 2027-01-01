# `client/` — Mobile/Web PWA Client Component

Self-contained React + TypeScript + Vite + Tailwind mobile-first PWA featuring real-time WebSocket `Chat`, Git-versioned `Visualize` pane, offline Service Worker shell caching (`public/sw.js`), and seamless 24/7 `gateway/` staging (plus direct-mode fallback).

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
