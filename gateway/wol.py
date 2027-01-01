"""Pure Wake-on-LAN / WoWLAN UDP magic packet builder and sender for the Edge Gateway."""

from __future__ import annotations

import logging
import re
import socket
from typing import Callable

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
