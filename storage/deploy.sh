#!/usr/bin/env bash
set -Eeuo pipefail

# Standalone deployment script for the `storage/` Linux Media Storage Tier (e.g. Surface Book).
# Reads `[storage]` from `agent-tunnel.toml`, builds `agent-tunnel-storage` in release mode,
# and deploys the binary + install.sh + config over SSH or locally (`--local`).
#
# Usage:
#   ./storage/deploy.sh [--config agent-tunnel.toml] [--ssh user@host]
#   ./storage/deploy.sh --local [--config agent-tunnel.toml]

STORAGE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$STORAGE_DIR/../agent-tunnel.example.toml" ]]; then
  REPO_ROOT="$(cd "$STORAGE_DIR/.." && pwd)"
else
  REPO_ROOT="$STORAGE_DIR"
fi

CONFIG_FILE="${AGENT_TUNNEL_CONFIG:-$REPO_ROOT/agent-tunnel.toml}"
SSH_TARGET=""
REMOTE_DIR="~/agent-tunnel-storage"
LOCAL_MODE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config) CONFIG_FILE="$2"; shift 2 ;;
    --ssh) SSH_TARGET="$2"; shift 2 ;;
    --remote-dir) REMOTE_DIR="$2"; shift 2 ;;
    --local) LOCAL_MODE=1; shift ;;
    -h|--help)
      sed -n '3,9p' "$0"
      exit 0
      ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

log() { printf '[agent-tunnel/storage] %s\n' "$*"; }

LOADER="$REPO_ROOT/config/loader.py"
if [[ "$LOCAL_MODE" -eq 0 && -z "$SSH_TARGET" && -f "$CONFIG_FILE" && -f "$LOADER" ]]; then
  SSH_TARGET="$(python3 "$LOADER" --config "$CONFIG_FILE" --get storage.ssh_target 2>/dev/null || true)"
fi

[[ -f "$HOME/.cargo/env" ]] && source "$HOME/.cargo/env"
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"
HOST_ARCH="$(uname -m)"
TARGET_ARCH="$HOST_ARCH"
if [[ "$LOCAL_MODE" -eq 0 && -n "$SSH_TARGET" ]]; then
  TARGET_ARCH="$(ssh -o BatchMode=yes "$SSH_TARGET" "uname -m" 2>/dev/null || echo "$HOST_ARCH")"
fi

if [[ "$TARGET_ARCH" == "$HOST_ARCH" ]]; then
  log "Building release agent-tunnel-storage binary natively (${HOST_ARCH})..."
  cargo build --release --manifest-path "$STORAGE_DIR/Cargo.toml"
  RUST_BIN="$STORAGE_DIR/target/release/agent-tunnel-storage"
elif [[ "$TARGET_ARCH" == "aarch64" || "$TARGET_ARCH" == "arm64" ]]; then
  log "Cross-compiling agent-tunnel-storage for ARM64 (${TARGET_ARCH})..."
  TARGET="aarch64-unknown-linux-gnu"
  if ! rustup target list --installed | grep -qx "$TARGET"; then
    rustup target add "$TARGET"
  fi
  if command -v zig >/dev/null 2>&1; then
    WRAPPER_DIR="$STORAGE_DIR/target/.zig-wrappers"
    mkdir -p "$WRAPPER_DIR"
    ZIG_BIN="$(command -v zig)"
    cat > "$WRAPPER_DIR/zig-cc" <<EOF
#!/usr/bin/env bash
args=()
for a in "\$@"; do
  case "\$a" in
    --target=*|-mfix-cortex-a53-843419|-fuse-ld=*) ;;
    *) args+=("\$a") ;;
  esac
done
exec "$ZIG_BIN" cc -target aarch64-linux-gnu.2.36 "\${args[@]}"
EOF
    cat > "$WRAPPER_DIR/zig-ar" <<EOF
#!/usr/bin/env bash
exec "$ZIG_BIN" ar "\$@"
EOF
    chmod +x "$WRAPPER_DIR/zig-cc" "$WRAPPER_DIR/zig-ar"
    CC_aarch64_unknown_linux_gnu="$WRAPPER_DIR/zig-cc" \
    AR_aarch64_unknown_linux_gnu="$WRAPPER_DIR/zig-ar" \
    CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER="$WRAPPER_DIR/zig-cc" \
      cargo build --release --target "$TARGET" --manifest-path "$STORAGE_DIR/Cargo.toml"
  elif command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
    CC_aarch64_unknown_linux_gnu=aarch64-linux-gnu-gcc \
    AR_aarch64_unknown_linux_gnu=aarch64-linux-gnu-ar \
    CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc \
      cargo build --release --target "$TARGET" --manifest-path "$STORAGE_DIR/Cargo.toml"
  else
    echo "ERROR: Cross-compiling storage/ to $TARGET requires 'zig' or 'aarch64-linux-gnu-gcc'." >&2
    exit 1
  fi
  RUST_BIN="$STORAGE_DIR/target/${TARGET}/release/agent-tunnel-storage"
else
  echo "ERROR: Remote storage host is '${TARGET_ARCH}' but local host is '${HOST_ARCH}'; unsupported cross-compile target." >&2
  exit 1
fi

if [[ ! -x "$RUST_BIN" ]]; then
  echo "ERROR: Built binary not found at $RUST_BIN" >&2
  exit 1
fi
log "Built binary: $RUST_BIN ($(du -h "$RUST_BIN" | awk '{print $1}'))"

if [[ "$LOCAL_MODE" -eq 1 || -z "$SSH_TARGET" ]]; then
  log "Installing storage/ locally..."
  mkdir -p "$STORAGE_DIR/bin"
  cp "$RUST_BIN" "$STORAGE_DIR/bin/agent-tunnel-storage"
  if [[ -f "$CONFIG_FILE" ]]; then
    exec bash "$STORAGE_DIR/install.sh" --config "$CONFIG_FILE"
  else
    exec bash "$STORAGE_DIR/install.sh"
  fi
fi

log "Deploying agent-tunnel-storage to ${SSH_TARGET}:${REMOTE_DIR} ..."
ssh -o BatchMode=yes "$SSH_TARGET" "mkdir -p ${REMOTE_DIR}/bin ${REMOTE_DIR}/config"
scp -o BatchMode=yes "$STORAGE_DIR/install.sh" "${SSH_TARGET}:${REMOTE_DIR}/"
[[ -f "$LOADER" ]] && scp -o BatchMode=yes "$LOADER" "${SSH_TARGET}:${REMOTE_DIR}/config/loader.py" || true
scp -o BatchMode=yes "$RUST_BIN" "${SSH_TARGET}:${REMOTE_DIR}/bin/agent-tunnel-storage.new"
ssh -o BatchMode=yes "$SSH_TARGET" "chmod 755 ${REMOTE_DIR}/bin/agent-tunnel-storage.new && mv -f ${REMOTE_DIR}/bin/agent-tunnel-storage.new ${REMOTE_DIR}/bin/agent-tunnel-storage"
if [[ -f "$CONFIG_FILE" ]]; then
  # Pre-create with 0600 so plaintext secrets are never world-readable, then remove after install.sh writes storage.env (0600).
  ssh -o BatchMode=yes "$SSH_TARGET" "install -m 600 /dev/null ${REMOTE_DIR}/agent-tunnel.toml"
  scp -o BatchMode=yes "$CONFIG_FILE" "${SSH_TARGET}:${REMOTE_DIR}/agent-tunnel.toml"
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod 600 ${REMOTE_DIR}/agent-tunnel.toml && trap 'rm -f ${REMOTE_DIR}/agent-tunnel.toml' EXIT && chmod +x ${REMOTE_DIR}/install.sh && bash ${REMOTE_DIR}/install.sh --config ${REMOTE_DIR}/agent-tunnel.toml"
else
  ssh -o BatchMode=yes "$SSH_TARGET" "chmod +x ${REMOTE_DIR}/install.sh && bash ${REMOTE_DIR}/install.sh"
fi
