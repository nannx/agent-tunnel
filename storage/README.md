# `storage/` — 24/7 Media & File Storage Tier (Rust)

Lightweight standalone Rust object-storage service (`agent-tunnel-storage`, ~1.7 MiB release binary, ~5 MiB idle RSS) designed to run 24/7 on a dedicated LAN Linux host behind `tailscale serve`.

Keeps large user uploads and agent-generated media (images, videos, audio clips, PDFs, archives) off the Edge Gateway (`gateway/`) while enabling direct mobile uploads and instant HTTP `206 Range` playback even while the GPU desktop (`server/`) is asleep.

## Protocol & Features

![4-Tier Multimodal Media Protocol](../docs/media-protocol.png)

- **Canonical HMAC-SHA256 Presign Contract:** Implements [`../protocol/storage_presign.json`](../protocol/storage_presign.json) identically with Rust (`gateway/rust/`) and Python (`gateway/`, `server/`).
- **Dual-Path Topology:**
  - **Public Tailscale HTTPS (`public_url`):** Mobile/web clients upload directly (single `PUT` or resumable chunked `POST /v1/uploads/{id}/parts/{n}` + `/complete` with SHA-256 verification) and stream downloads via `gateway/` `307` redirects.
  - **Fast LAN HTTP (`lan_url`):** Desktop `server/` pulls user inputs and pushes preprocessed previews/agent outputs over LAN without hairpinning through Tailscale.
- **Zero-Copy Streaming & Inline Previews:** Serves HTTP `206 Range` scrubbing for video/audio, `disp=inline` for PDFs & images, and `disp=attachment` for downloads with strict path-traversal protection.
- **Automatic Disk Hygiene:** Enforces `max_upload_mb` and `max_disk_gb` quotas and expires orphaned incomplete uploads (`orphan_upload_ttl_hours`).
- **XDG-Standard Self-Contained Install:** Installs binary + `0600` env file under `~/.local/share/agent-tunnel-storage` and stores objects under `~/.local/state/agent-tunnel-storage` (configurable via `[storage].data_dir`).

## Configuration (`agent-tunnel.toml`)
```toml
[storage]
enabled = true
ssh_target = "user@storage-host"
public_url = "https://storage-host.your-tailnet.ts.net:8443"
lan_url = "http://192.168.1.60:8788"   # Optional fast LAN endpoint for Desktop server
bind_host = "0.0.0.0"
bind_port = 8788
tailscale_port = 8443
data_dir = "~/.local/state/agent-tunnel-storage"
secret = "<openssl rand -hex 32>"
presign_ttl_sec = 3600
max_upload_mb = 500
max_disk_gb = 100
orphan_upload_ttl_hours = 24
```

## Deploy
```bash
# Build release binary (native x86_64/ARM64 or zig/gcc ARM64 cross-compile) and deploy over SSH
./storage/deploy.sh

# Or install directly on the storage host
./storage/deploy.sh --local --config /path/to/agent-tunnel.toml
```

## Test
```bash
cargo test --manifest-path storage/Cargo.toml
```
