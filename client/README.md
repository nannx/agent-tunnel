# `client/` — Mobile/Web PWA Client Component

Self-contained React + TypeScript + Vite + Tailwind mobile-first PWA featuring real-time WebSocket `Chat`, Git-versioned `Visualize` pane, offline Service Worker shell caching (`public/sw.js`), and automatic `hook/` wake-on-message queuing.

## Isolation & Deployment Modes
1. **Bundled (same-origin with `server/`):** Leave `[client].server_url = ""` in `agent-tunnel.toml`. `server/` serves `client/dist/` directly.
2. **Standalone (different host/origin):** Set `[client].server_url = "https://your-server.ts.net"` and `[client].public_url = "https://your-client-host"` in `agent-tunnel.toml`. `server/` automatically allows CORS from `client.public_url`, and `client/deploy.sh` writes `runtime-config.json` into `dist/`.

## Build & Deploy
```bash
./client/deploy.sh
# Or push built static bundle to a remote static host:
./client/deploy.sh --target user@webhost:/var/www/agent-tunnel
```
