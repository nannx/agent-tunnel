#!/usr/bin/env bash
set -Eeuo pipefail

# Cross-compile agent-tunnel-gateway for Raspberry Pi 64-bit (aarch64-unknown-linux-gnu, glibc 2.36+)
# Uses zig cc when available (zero root/apt required) or aarch64-linux-gnu-gcc fallback,
# or builds natively when invoked directly on an aarch64 host.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CRATE_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
TARGET="${GATEWAY_RUST_TARGET:-aarch64-unknown-linux-gnu}"
GLIBC_VER="${GATEWAY_RUST_GLIBC:-2.36}"

if [[ -f "$HOME/.cargo/env" ]]; then
  # shellcheck disable=SC1091
  source "$HOME/.cargo/env"
fi
export PATH="$HOME/.local/bin:$HOME/.cargo/bin:$PATH"

if ! command -v cargo >/dev/null 2>&1; then
  echo "ERROR: cargo not found. Install Rust via https://rustup.rs" >&2
  exit 1
fi

cd "$CRATE_DIR"

HOST_ARCH="$(uname -m)"
if [[ "$HOST_ARCH" == "aarch64" || "$HOST_ARCH" == "arm64" ]]; then
  cargo build --release
  BIN_PATH="$CRATE_DIR/target/release/agent-tunnel-gateway"
else
  if ! rustup target list --installed | grep -qx "$TARGET"; then
    rustup target add "$TARGET"
  fi
  if command -v zig >/dev/null 2>&1; then
    WRAPPER_DIR="$CRATE_DIR/target/.zig-wrappers"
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
exec "$ZIG_BIN" cc -target aarch64-linux-gnu.${GLIBC_VER} "\${args[@]}"
EOF
    cat > "$WRAPPER_DIR/zig-ar" <<EOF
#!/usr/bin/env bash
exec "$ZIG_BIN" ar "\$@"
EOF
    chmod +x "$WRAPPER_DIR/zig-cc" "$WRAPPER_DIR/zig-ar"
    CC_aarch64_unknown_linux_gnu="$WRAPPER_DIR/zig-cc" \
    AR_aarch64_unknown_linux_gnu="$WRAPPER_DIR/zig-ar" \
    CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER="$WRAPPER_DIR/zig-cc" \
      cargo build --release --target "$TARGET"
  elif command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
    CC_aarch64_unknown_linux_gnu=aarch64-linux-gnu-gcc \
    AR_aarch64_unknown_linux_gnu=aarch64-linux-gnu-ar \
    CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_LINKER=aarch64-linux-gnu-gcc \
      cargo build --release --target "$TARGET"
  else
    echo "ERROR: Cross-compiling to $TARGET requires 'zig' or 'aarch64-linux-gnu-gcc'." >&2
    exit 1
  fi
  BIN_PATH="$CRATE_DIR/target/${TARGET}/release/agent-tunnel-gateway"
fi

echo "$BIN_PATH"
