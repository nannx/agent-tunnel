use std::net::UdpSocket;
use tracing::warn;

pub fn parse_mac_bytes(mac: &str) -> Result<[u8; 6], String> {
    let cleaned: String = mac
        .chars()
        .filter(|c| !matches!(c, ':' | '-' | '.' | ' ' | '\t' | '\n' | '\r'))
        .collect();
    if cleaned.len() != 12 || !cleaned.chars().all(|c| c.is_ascii_hexdigit()) {
        return Err(format!("Invalid MAC address: {mac:?}"));
    }
    let mut out = [0u8; 6];
    for i in 0..6 {
        let byte_str = &cleaned[i * 2..i * 2 + 2];
        out[i] = u8::from_str_radix(byte_str, 16)
            .map_err(|_| format!("Invalid MAC address: {mac:?}"))?;
    }
    Ok(out)
}

pub fn build_magic_packet(mac: &str) -> Result<[u8; 102], String> {
    let bytes = parse_mac_bytes(mac)?;
    let mut pkt = [0u8; 102];
    pkt[..6].fill(0xff);
    for i in 0..16 {
        let start = 6 + i * 6;
        pkt[start..start + 6].copy_from_slice(&bytes);
    }
    Ok(pkt)
}

pub fn send_wol_packets(
    macs: &[String],
    broadcast_addrs: &[String],
    port: u16,
) -> Result<usize, String> {
    if macs.is_empty() {
        return Err("No desktop MAC addresses configured".to_string());
    }
    let mut targets: Vec<String> = broadcast_addrs
        .iter()
        .map(|a| a.trim().to_string())
        .filter(|a| !a.is_empty())
        .collect();
    if targets.is_empty() {
        targets.push("255.255.255.255".to_string());
    }
    let mut ports = vec![port];
    if port == 9 {
        ports.push(7);
    }
    let mut packets = Vec::with_capacity(macs.len());
    for mac in macs {
        packets.push(build_magic_packet(mac)?);
    }
    let sock = UdpSocket::bind("0.0.0.0:0").map_err(|e| format!("UDP bind failed: {e}"))?;
    sock.set_broadcast(true)
        .map_err(|e| format!("SO_BROADCAST failed: {e}"))?;

    let mut sent = 0usize;
    for pkt in &packets {
        for addr in &targets {
            for &dst_port in &ports {
                match sock.send_to(pkt, (addr.as_str(), dst_port)) {
                    Ok(_) => sent += 1,
                    Err(e) => warn!("Failed sending WoL packet to {addr}:{dst_port}: {e}"),
                }
            }
        }
    }
    Ok(sent)
}
