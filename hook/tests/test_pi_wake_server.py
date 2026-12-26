"""Standalone tests for the self-contained `hook/` Wake-on-LAN webhook component."""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time
import urllib.error
import urllib.request

import pytest

from hook.pi_wake_server import (
    WakeAgentConfig,
    WakeServiceState,
    build_magic_packet,
    create_wake_http_server,
    parse_mac_bytes,
)


def test_pi_wake_magic_packet_and_http_server(tmp_path: Path) -> None:
    mac = "aa:bb:cc:dd:ee:01"
    raw = parse_mac_bytes(mac)
    assert len(raw) == 6
    pkt = build_magic_packet(mac)
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:] == raw * 16

    sent_calls: list[tuple[list[str], list[str], int]] = []

    def fake_sender(macs: list[str], addrs: list[str], port: int) -> int:
        sent_calls.append((list(macs), list(addrs), port))
        return len(macs) * len(addrs)

    cfg = WakeAgentConfig(
        bind_host="127.0.0.1",
        bind_port=0,
        desktop_macs=[mac, "aa:bb:cc:dd:ee:02"],
        broadcast_addrs=["192.0.2.255"],
        allowed_origins=["https://my-desktop.example.ts.net"],
        allowed_logins=["alice@example.com"],
        require_tailscale_header=True,
        wake_token="top-secret",
        cooldown_sec=5.0,
        burst_repeats=1,
        state_file=tmp_path / "pi_state.json",
    )
    state = WakeServiceState(cfg, sender=fake_sender)
    server = create_wake_http_server(state, host="127.0.0.1", port=0)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"

    def req(
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        body: dict | None = None,
    ) -> tuple[int, dict[str, str], dict | None]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        r = urllib.request.Request(f"{base}{path}", data=data, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(r, timeout=3) as resp:
                raw_body = resp.read().decode("utf-8")
                return resp.status, dict(resp.headers.items()), json.loads(raw_body) if raw_body else None
        except urllib.error.HTTPError as err:
            raw_body = err.read().decode("utf-8")
            return err.code, dict(err.headers.items()), json.loads(raw_body) if raw_body else None

    try:
        # 1. Strict CORS preflight
        code, hdrs, _ = req(
            "OPTIONS", "/wake", headers={"Origin": "https://my-desktop.example.ts.net"}
        )
        assert code == 204
        assert hdrs.get("Access-Control-Allow-Origin") == "https://my-desktop.example.ts.net"

        code, _, _ = req("OPTIONS", "/wake", headers={"Origin": "https://evil.example"})
        assert code == 403

        # 2. Auth enforcement
        code, _, _ = req("POST", "/wake")
        assert code == 401

        code, _, _ = req(
            "POST",
            "/wake",
            headers={"Tailscale-User-Login": "intruder@example.com", "X-Wake-Token": "top-secret"},
        )
        assert code == 403

        code, _, _ = req(
            "POST",
            "/wake",
            headers={"Tailscale-User-Login": "alice@example.com", "X-Wake-Token": "wrong"},
        )
        assert code == 403

        # 3. Authorized wake + coalescing
        auth_headers = {
            "Origin": "https://my-desktop.example.ts.net",
            "Tailscale-User-Login": "alice@example.com",
            "X-Wake-Token": "top-secret",
            "Content-Type": "application/json",
        }
        code, hdrs, payload = req("POST", "/", headers=auth_headers, body={"reason": "pwa_test"})
        assert code == 200
        assert payload is not None and payload["status"] == "waking"
        assert payload["sent_count"] == 2
        assert hdrs.get("Access-Control-Allow-Origin") == "https://my-desktop.example.ts.net"
        assert len(sent_calls) == 1

        # Immediate second wake is coalesced within cooldown_sec
        code, _, payload = req("POST", "/wake", headers=auth_headers, body={"reason": "dup"})
        assert code == 200
        assert payload is not None and payload["status"] == "coalesced"
        assert len(sent_calls) == 1

        # 4. Schedule sync persists to state file and appears in /health
        target_epoch = time.time() + 1800
        code, _, payload = req(
            "POST", "/schedule", headers=auth_headers, body={"next_wake_at": target_epoch}
        )
        assert code == 200
        assert payload is not None and payload["next_wake_at"] == pytest.approx(target_epoch)
        assert (tmp_path / "pi_state.json").is_file()

        code, _, health = req("GET", "/health", headers=auth_headers)
        assert code == 200
        assert health is not None and health["total_wakes"] == 1
        assert health["next_wake_at"] == pytest.approx(target_epoch)
    finally:
        server.shutdown()
        state.stop()
        server.server_close()


def test_send_wol_packets_dual_ports() -> None:
    from hook.pi_wake_server import send_wol_packets

    sent_frames: list[tuple[bytes, tuple[str, int]]] = []

    class FakeSocket:
        def setsockopt(self, level: int, optname: int, value: int) -> None:
            return

        def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
            sent_frames.append((data, addr))
            return len(data)

        def close(self) -> None:
            return

    count = send_wol_packets(
        ["aa:bb:cc:dd:ee:01"],
        ["192.0.2.255", "192.0.2.50"],
        port=9,
        sock_factory=FakeSocket,  # type: ignore[arg-type]
    )
    assert count == 4
    assert [(addr, port) for _, (addr, port) in sent_frames] == [
        ("192.0.2.255", 9),
        ("192.0.2.255", 7),
        ("192.0.2.50", 9),
        ("192.0.2.50", 7),
    ]
    assert all(len(pkt) == 102 for pkt, _ in sent_frames)
