"""Unit tests for the Wake-on-LAN / WoWLAN packet helpers (`gateway/wol.py`)."""

from __future__ import annotations

import pytest

from gateway.wol import (
    build_magic_packet,
    parse_mac_bytes,
    send_wol_packets,
)


def test_parse_mac_and_build_magic_packet() -> None:
    mac = "aa:bb:cc:dd:ee:01"
    raw = parse_mac_bytes(mac)
    assert len(raw) == 6
    assert parse_mac_bytes("AA-BB-CC-DD-EE-01") == raw
    assert parse_mac_bytes("aabb.ccdd.ee01") == raw

    pkt = build_magic_packet(mac)
    assert len(pkt) == 102
    assert pkt[:6] == b"\xff" * 6
    assert pkt[6:] == raw * 16

    with pytest.raises(ValueError):
        parse_mac_bytes("not-a-mac")


def test_send_wol_packets_dual_ports_and_validation() -> None:
    sent_frames: list[tuple[bytes, tuple[str, int]]] = []

    class FakeSocket:
        def setsockopt(self, level: int, optname: int, value: int) -> None:
            return

        def sendto(self, data: bytes, addr: tuple[str, int]) -> int:
            sent_frames.append((data, addr))
            return len(data)

        def close(self) -> None:
            return

    with pytest.raises(ValueError):
        send_wol_packets([], ["192.0.2.255"], sock_factory=FakeSocket)  # type: ignore[arg-type]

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

    sent_frames.clear()
    count_default = send_wol_packets(
        ["aa:bb:cc:dd:ee:01"],
        [],
        port=7,
        sock_factory=FakeSocket,  # type: ignore[arg-type]
    )
    assert count_default == 1
    assert [(addr, port) for _, (addr, port) in sent_frames] == [("255.255.255.255", 7)]
