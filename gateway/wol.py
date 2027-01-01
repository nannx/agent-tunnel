#!/usr/bin/env python3
"""Minimal zero-dependency Wake-on-LAN / WoWLAN webhook server for Raspberry Pi.

Designed for Option B: all normal agent-tunnel traffic stays direct (Phone <-> Desktop),
while this tiny stdlib daemon listens behind `tailscale serve --bg --set-path /wake http://127.0.0.1:8787`
and translates authenticated HTTPS POST requests (plus optional backup scheduled wake timers)
into local LAN UDP Magic Packets.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import signal
import socket
import sys
import threading
import time
from typing import Any, Callable

logging.basicConfig(
    level=os.environ.get("WAKE_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [agent-tunnel-wake] %(levelname)s %(message)s",
)
logger = logging.getLogger("agent_tunnel_wake")

_MAC_RE = re.compile(r"^[0-9a-fA-F]{12}$")


def parse_mac_bytes(mac: str) -> bytes:
    """Parse a MAC address (aa:bb:cc:dd:ee:ff or aa-bb-...) into 6 raw bytes."""
    cleaned = re.sub(r"[:\-\.\s]", "", mac or "").strip()
    if not _MAC_RE.match(cleaned):
        raise ValueError(f"Invalid MAC address: {mac!r}")
    return bytes.fromhex(cleaned)


def build_magic_packet(mac: str) -> bytes:
    """Build standard 102-byte Wake-on-LAN / WoWLAN magic packet (6x 0xFF + 16x MAC)."""
    return b"\xff" * 6 + parse_mac_bytes(mac) * 16


def send_wol_packets(
    macs: list[str],
    broadcast_addrs: list[str],
    *,
    port: int = 9,
    sock_factory: Callable[[], socket.socket] | None = None,
) -> int:
    """Send UDP magic packets for every configured MAC across every configured broadcast/target IP."""
    if not macs:
        raise ValueError("No desktop MAC addresses configured")
    targets = [addr.strip() for addr in broadcast_addrs if addr and addr.strip()]
    if not targets:
        targets = ["255.255.255.255"]
    ports = [port] + ([7] if port == 9 else [])
    packets = [build_magic_packet(mac) for mac in macs]
    sent = 0
    sock = sock_factory() if sock_factory else socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for pkt in packets:
            for addr in targets:
                for dst_port in ports:
                    try:
                        sock.sendto(pkt, (addr, dst_port))
                        sent += 1
                    except OSError as exc:
                        logger.warning("Failed sending WoL packet to %s:%d: %s", addr, dst_port, exc)
    finally:
        sock.close()
    return sent


def _split_csv(val: str | None) -> list[str]:
    if not val:
        return []
    return [item.strip() for item in val.split(",") if item.strip()]


@dataclass
class WakeAgentConfig:
    bind_host: str = "127.0.0.1"
    bind_port: int = 8787
    desktop_macs: list[str] = field(default_factory=list)
    broadcast_addrs: list[str] = field(default_factory=lambda: ["255.255.255.255"])
    desktop_ip: str | None = None
    wol_port: int = 9
    allowed_origins: list[str] = field(default_factory=list)
    allowed_logins: list[str] = field(default_factory=list)
    require_tailscale_header: bool = True
    wake_token: str | None = None
    cooldown_sec: float = 2.0
    burst_repeats: int = 3
    burst_interval_sec: float = 1.2
    state_file: Path = field(
        default_factory=lambda: Path.home() / ".local" / "state" / "agent-tunnel-hook" / "state.json"
    )

    @classmethod
    def from_env(cls) -> "WakeAgentConfig":
        macs = _split_csv(os.environ.get("WAKE_DESKTOP_MACS"))
        broadcasts = _split_csv(os.environ.get("WAKE_BROADCAST_ADDRS")) or ["255.255.255.255"]
        desktop_ip = (os.environ.get("WAKE_DESKTOP_IP") or "").strip() or None
        if desktop_ip and desktop_ip not in broadcasts:
            broadcasts.append(desktop_ip)
        req_ts = os.environ.get("WAKE_REQUIRE_TAILSCALE_HEADER", "true").strip().lower() not in (
            "0",
            "false",
            "no",
        )
        state_raw = os.environ.get("WAKE_STATE_FILE", "").strip()
        state_file = (
            Path(state_raw).expanduser()
            if state_raw
            else Path.home() / ".local" / "state" / "agent-tunnel-hook" / "state.json"
        )
        return cls(
            bind_host=os.environ.get("WAKE_BIND_HOST", "127.0.0.1").strip(),
            bind_port=int(os.environ.get("WAKE_BIND_PORT", "8787")),
            desktop_macs=macs,
            broadcast_addrs=broadcasts,
            desktop_ip=desktop_ip,
            wol_port=int(os.environ.get("WAKE_WOL_PORT", "9")),
            allowed_origins=_split_csv(os.environ.get("WAKE_ALLOWED_ORIGINS")),
            allowed_logins=_split_csv(os.environ.get("WAKE_ALLOWED_LOGINS")),
            require_tailscale_header=req_ts,
            wake_token=(os.environ.get("WAKE_TOKEN") or "").strip() or None,
            cooldown_sec=float(os.environ.get("WAKE_COOLDOWN_SEC", "2.0")),
            burst_repeats=max(1, int(os.environ.get("WAKE_BURST_REPEATS", "3"))),
            burst_interval_sec=max(0.2, float(os.environ.get("WAKE_BURST_INTERVAL_SEC", "1.2"))),
            state_file=state_file,
        )


class WakeServiceState:
    """Thread-safe wake burst coalescer and persistent backup scheduled-wakeup timer."""

    def __init__(
        self,
        config: WakeAgentConfig,
        *,
        sender: Callable[[list[str], list[str], int], int] | None = None,
        now_fn: Callable[[], float] | None = None,
    ) -> None:
        self.config = config
        self._sender = sender or (
            lambda macs, addrs, port: send_wol_packets(macs, addrs, port=port)
        )
        self._now = now_fn or time.time
        self._lock = threading.Lock()
        self._last_wake_at: float = 0.0
        self._total_wakes: int = 0
        self._next_wake_at: float | None = None
        self._stop_event = threading.Event()
        self._timer_thread: threading.Thread | None = None
        self._load_state()

    def _load_state(self) -> None:
        try:
            if self.config.state_file.is_file():
                data = json.loads(self.config.state_file.read_text(encoding="utf-8"))
                val = data.get("next_wake_at")
                if isinstance(val, (int, float)) and val > self._now():
                    self._next_wake_at = float(val)
        except Exception:
            logger.debug("Could not load persisted wake state", exc_info=True)

    def _save_state_unlocked(self) -> None:
        try:
            self.config.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.config.state_file.write_text(
                json.dumps({"next_wake_at": self._next_wake_at}, indent=2),
                encoding="utf-8",
            )
        except Exception:
            logger.warning("Could not persist wake state to %s", self.config.state_file)

    def start_scheduler(self) -> None:
        if self._timer_thread and self._timer_thread.is_alive():
            return
        self._timer_thread = threading.Thread(
            target=self._scheduler_loop, name="pi-wake-scheduler", daemon=True
        )
        self._timer_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._timer_thread and self._timer_thread.is_alive():
            self._timer_thread.join(timeout=2.0)

    def trigger_wake(self, *, reason: str = "http", async_repeats: bool = True) -> dict[str, Any]:
        now = self._now()
        with self._lock:
            if (now - self._last_wake_at) < self.config.cooldown_sec:
                return {
                    "ok": True,
                    "status": "coalesced",
                    "reason": reason,
                    "macs": list(self.config.desktop_macs),
                    "sent_count": 0,
                    "cooldown_sec": self.config.cooldown_sec,
                }
            self._last_wake_at = now
            self._total_wakes += 1

        sent = self._sender(
            self.config.desktop_macs, self.config.broadcast_addrs, self.config.wol_port
        )
        logger.info("Sent %d WoL magic packet(s) for %s (reason=%s)", sent, self.config.desktop_macs, reason)

        if async_repeats and self.config.burst_repeats > 1:
            t = threading.Thread(
                target=self._send_followups,
                args=(self.config.burst_repeats - 1, self.config.burst_interval_sec),
                daemon=True,
            )
            t.start()

        return {
            "ok": True,
            "status": "waking",
            "reason": reason,
            "macs": list(self.config.desktop_macs),
            "sent_count": sent,
            "repeats_scheduled": max(0, self.config.burst_repeats - 1) if async_repeats else 0,
        }

    def _send_followups(self, count: int, interval: float) -> None:
        for _ in range(count):
            if self._stop_event.wait(interval):
                return
            try:
                self._sender(
                    self.config.desktop_macs, self.config.broadcast_addrs, self.config.wol_port
                )
            except Exception:
                logger.debug("Follow-up WoL send failed", exc_info=True)

    def set_next_wake_at(self, epoch: float | None) -> dict[str, Any]:
        with self._lock:
            self._next_wake_at = float(epoch) if epoch and float(epoch) > 0 else None
            self._save_state_unlocked()
            saved = self._next_wake_at
        logger.info("Updated backup scheduled wake_at=%s", saved)
        return {"ok": True, "next_wake_at": saved}

    def health_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "service": "agent-tunnel-hook",
                "desktop_macs": list(self.config.desktop_macs),
                "broadcast_addrs": list(self.config.broadcast_addrs),
                "desktop_ip": self.config.desktop_ip,
                "last_wake_at": self._last_wake_at or None,
                "total_wakes": self._total_wakes,
                "next_wake_at": self._next_wake_at,
            }

    def _scheduler_loop(self) -> None:
        while not self._stop_event.wait(2.0):
            due_now = False
            with self._lock:
                if self._next_wake_at is not None and self._now() >= self._next_wake_at:
                    self._next_wake_at = None
                    self._save_state_unlocked()
                    due_now = True
            if due_now:
                try:
                    self.trigger_wake(reason="scheduled_backup", async_repeats=True)
                except Exception:
                    logger.exception("Scheduled backup wake failed")


def create_wake_http_server(
    state: WakeServiceState,
    *,
    host: str | None = None,
    port: int | None = None,
) -> ThreadingHTTPServer:
    cfg = state.config

    class WakeRequestHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _cors_origin(self) -> str | None:
            origin = self.headers.get("Origin")
            if not origin:
                return None
            if not cfg.allowed_origins:
                return origin
            if origin in cfg.allowed_origins:
                return origin
            return None

        def _send_cors_headers(self) -> None:
            allowed = self._cors_origin()
            if allowed:
                self.send_header("Access-Control-Allow-Origin", allowed)
                self.send_header("Vary", "Origin")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type, Authorization, X-Wake-Token")
                self.send_header("Access-Control-Max-Age", "600")

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorize(self) -> tuple[bool, int, str]:
            # Check Tailscale-User-Login when required
            if cfg.require_tailscale_header:
                login = (self.headers.get("Tailscale-User-Login") or "").strip()
                if not login:
                    return False, 401, "Missing Tailscale-User-Login header"
                if cfg.allowed_logins and login not in cfg.allowed_logins:
                    return False, 403, "Tailscale user not allowed"
            # Optional shared token defense-in-depth
            if cfg.wake_token:
                provided = (self.headers.get("X-Wake-Token") or "").strip()
                if not provided:
                    auth = (self.headers.get("Authorization") or "").strip()
                    if auth.lower().startswith("bearer "):
                        provided = auth[7:].strip()
                if provided != cfg.wake_token:
                    return False, 403, "Invalid X-Wake-Token"
            return True, 200, "ok"

        def _normalized_path(self) -> str:
            path = (self.path or "/").split("?", 1)[0].rstrip("/") or "/"
            if path == "/wake":
                return "/"
            if path.startswith("/wake/"):
                return path[len("/wake") :]
            return path

        def do_OPTIONS(self) -> None:
            origin = self.headers.get("Origin")
            if origin and cfg.allowed_origins and origin not in cfg.allowed_origins:
                self._send_json(403, {"ok": False, "detail": "Origin not allowed"})
                return
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = self._normalized_path()
            if path not in ("/", "/health"):
                self._send_json(404, {"ok": False, "detail": "Not found"})
                return
            ok, code, err = self._authorize()
            if not ok:
                self._send_json(code, {"ok": False, "detail": err})
                return
            self._send_json(200, state.health_snapshot())

        def do_POST(self) -> None:
            ok, code, err = self._authorize()
            if not ok:
                self._send_json(code, {"ok": False, "detail": err})
                return
            path = self._normalized_path()
            length = int(self.headers.get("Content-Length", "0") or 0)
            body_raw = self.rfile.read(min(length, 16384)) if length > 0 else b""
            data: dict[str, Any] = {}
            if body_raw:
                try:
                    parsed = json.loads(body_raw.decode("utf-8"))
                    if isinstance(parsed, dict):
                        data = parsed
                except Exception:
                    self._send_json(400, {"ok": False, "detail": "Invalid JSON body"})
                    return

            if path == "/":
                try:
                    res = state.trigger_wake(reason=str(data.get("reason") or "pwa"))
                except ValueError as exc:
                    self._send_json(500, {"ok": False, "detail": str(exc)})
                    return
                self._send_json(200, res)
                return

            if path == "/schedule":
                next_wake = data.get("next_wake_at")
                if next_wake is not None and not isinstance(next_wake, (int, float)):
                    self._send_json(400, {"ok": False, "detail": "next_wake_at must be epoch number or null"})
                    return
                res = state.set_next_wake_at(float(next_wake) if next_wake is not None else None)
                self._send_json(200, res)
                return

            self._send_json(404, {"ok": False, "detail": "Not found"})

    bind_host = host if host is not None else cfg.bind_host
    bind_port = port if port is not None else cfg.bind_port
    server = ThreadingHTTPServer((bind_host, bind_port), WakeRequestHandler)
    return server


def main() -> int:
    cfg = WakeAgentConfig.from_env()
    if not cfg.desktop_macs:
        logger.error("WAKE_DESKTOP_MACS is required (e.g. aa:bb:cc:dd:ee:ff)")
        return 2
    state = WakeServiceState(cfg)
    state.start_scheduler()
    server = create_wake_http_server(state)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        logger.info("Shutting down agent-tunnel-hook...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)
    logger.info(
        "Listening on http://%s:%d -> MACs=%s broadcasts=%s origins=%s",
        cfg.bind_host,
        cfg.bind_port,
        cfg.desktop_macs,
        cfg.broadcast_addrs,
        cfg.allowed_origins or ["*"],
    )
    try:
        server.serve_forever()
    finally:
        state.stop()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
