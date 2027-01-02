use std::env;
use std::path::PathBuf;
use std::time::Duration;

use crate::protocol::HEARTBEAT_TIMEOUT_SEC;

pub fn safe_duration(secs: f64, fallback_secs: f64) -> Duration {
    let clamped = if secs.is_finite() && secs > 0.0 {
        secs
    } else {
        fallback_secs.max(0.05)
    };
    Duration::try_from_secs_f64(clamped)
        .unwrap_or_else(|_| Duration::from_secs_f64(fallback_secs.max(0.05)))
}

fn split_csv(val: Option<&str>) -> Vec<String> {
    match val {
        None => Vec::new(),
        Some(s) => s
            .split(',')
            .map(|item| item.trim().to_string())
            .filter(|item| !item.is_empty())
            .collect(),
    }
}

fn first_env(names: &[&str]) -> String {
    for name in names {
        if let Ok(val) = env::var(name) {
            let trimmed = val.trim();
            if !trimmed.is_empty() {
                return trimmed.to_string();
            }
        }
    }
    String::new()
}

fn to_bool(val: &str, default: bool) -> bool {
    if val.is_empty() {
        return default;
    }
    matches!(val.to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

fn to_u16(val: &str, default: u16) -> u16 {
    if val.is_empty() {
        return default;
    }
    val.parse().unwrap_or(default)
}

fn to_usize(val: &str, default: usize) -> usize {
    if val.is_empty() {
        return default;
    }
    val.parse().unwrap_or(default)
}

fn to_f64(val: &str, default: f64) -> f64 {
    if val.is_empty() {
        return default;
    }
    val.parse::<f64>()
        .ok()
        .filter(|v| v.is_finite() && *v > 0.0)
        .unwrap_or(default)
}

fn expand_tilde(raw: &str) -> PathBuf {
    if let Some(rest) = raw.strip_prefix("~/") {
        if let Ok(home) = env::var("HOME") {
            return PathBuf::from(home).join(rest);
        }
    } else if raw == "~" {
        if let Ok(home) = env::var("HOME") {
            return PathBuf::from(home);
        }
    }
    PathBuf::from(raw)
}

fn default_state_dir() -> PathBuf {
    let home = env::var("HOME").unwrap_or_else(|_| ".".to_string());
    PathBuf::from(home)
        .join(".local")
        .join("state")
        .join("agent-tunnel-gateway")
}

#[derive(Debug, Clone)]
pub struct GatewayConfig {
    pub bind_host: String,
    pub bind_port: u16,
    pub upstream_url: String,
    pub public_url: String,
    pub desktop_macs: Vec<String>,
    pub broadcast_addrs: Vec<String>,
    pub desktop_ip: Option<String>,
    pub wol_port: u16,
    pub allowed_origins: Vec<String>,
    pub allowed_logins: Vec<String>,
    pub require_tailscale_header: bool,
    pub gateway_token: Option<String>,
    pub wake_on_app_open: bool,
    pub wake_timeout_sec: f64,
    pub wol_cooldown_sec: f64,
    pub wol_burst_repeats: usize,
    pub wol_burst_interval_sec: f64,
    pub wol_retry_interval_sec: f64,
    pub health_probe_interval_sec: f64,
    pub tunnel_heartbeat_timeout_sec: f64,
    pub state_dir: PathBuf,
    pub client_dist_dir: Option<PathBuf>,
    pub ntfy_base_url: Option<String>,
    pub storage_public_url: String,
    pub storage_lan_url: String,
    pub storage_secret: String,
    pub storage_presign_ttl_sec: u64,
    pub storage_max_upload_mb: u64,
}

impl Default for GatewayConfig {
    fn default() -> Self {
        Self {
            bind_host: "127.0.0.1".to_string(),
            bind_port: 8787,
            upstream_url: String::new(),
            public_url: String::new(),
            desktop_macs: Vec::new(),
            broadcast_addrs: vec!["255.255.255.255".to_string()],
            desktop_ip: None,
            wol_port: 9,
            allowed_origins: Vec::new(),
            allowed_logins: Vec::new(),
            require_tailscale_header: true,
            gateway_token: None,
            wake_on_app_open: false,
            wake_timeout_sec: 90.0,
            wol_cooldown_sec: 2.0,
            wol_burst_repeats: 3,
            wol_burst_interval_sec: 1.2,
            wol_retry_interval_sec: 10.0,
            health_probe_interval_sec: 1.5,
            tunnel_heartbeat_timeout_sec: HEARTBEAT_TIMEOUT_SEC,
            state_dir: default_state_dir(),
            client_dist_dir: None,
            ntfy_base_url: None,
            storage_public_url: String::new(),
            storage_lan_url: String::new(),
            storage_secret: String::new(),
            storage_presign_ttl_sec: 3600,
            storage_max_upload_mb: 500,
        }
    }
}

impl GatewayConfig {
    pub fn normalize(mut self) -> Self {
        self.upstream_url = self.upstream_url.trim().trim_end_matches('/').to_string();
        self.public_url = self.public_url.trim().trim_end_matches('/').to_string();
        self.storage_public_url = self
            .storage_public_url
            .trim()
            .trim_end_matches('/')
            .to_string();
        self.storage_lan_url = self
            .storage_lan_url
            .trim()
            .trim_end_matches('/')
            .to_string();
        self.storage_secret = self.storage_secret.trim().to_string();
        self.gateway_token = self
            .gateway_token
            .map(|t| t.trim().to_string())
            .filter(|t| !t.is_empty());
        self.desktop_ip = self
            .desktop_ip
            .map(|ip| ip.trim().to_string())
            .filter(|ip| !ip.is_empty());
        if self.broadcast_addrs.is_empty() {
            self.broadcast_addrs = vec!["255.255.255.255".to_string()];
        }
        if let Some(ref ip) = self.desktop_ip {
            if !self.broadcast_addrs.contains(ip) {
                self.broadcast_addrs.push(ip.clone());
            }
        }
        self
    }

    pub fn from_env() -> Self {
        let macs_raw = first_env(&["GATEWAY_DESKTOP_MACS", "WAKE_DESKTOP_MACS"]);
        let macs = split_csv(if macs_raw.is_empty() { None } else { Some(&macs_raw) });
        let bcast_raw = first_env(&["GATEWAY_BROADCAST_ADDRS", "WAKE_BROADCAST_ADDRS"]);
        let mut broadcasts = split_csv(if bcast_raw.is_empty() { None } else { Some(&bcast_raw) });
        if broadcasts.is_empty() {
            broadcasts.push("255.255.255.255".to_string());
        }
        let desktop_ip_raw = first_env(&["GATEWAY_DESKTOP_IP", "WAKE_DESKTOP_IP"]);
        let desktop_ip = if desktop_ip_raw.is_empty() {
            None
        } else {
            Some(desktop_ip_raw)
        };
        let token_raw = first_env(&["GATEWAY_TOKEN", "WAKE_TOKEN"]);
        let state_raw = first_env(&["GATEWAY_STATE_DIR", "WAKE_STATE_DIR"]);
        let state_dir = if state_raw.is_empty() {
            default_state_dir()
        } else {
            expand_tilde(&state_raw)
        };
        let dist_raw = first_env(&["GATEWAY_CLIENT_DIST_DIR"]);
        let client_dist_dir = if dist_raw.is_empty() {
            None
        } else {
            Some(expand_tilde(&dist_raw))
        };
        let origins_raw = first_env(&["GATEWAY_ALLOWED_ORIGINS", "WAKE_ALLOWED_ORIGINS"]);
        let logins_raw = first_env(&["GATEWAY_ALLOWED_LOGINS", "WAKE_ALLOWED_LOGINS"]);
        let ntfy_raw = first_env(&["GATEWAY_NTFY_BASE_URL"]);

        Self {
            bind_host: {
                let h = first_env(&["GATEWAY_BIND_HOST", "WAKE_BIND_HOST"]);
                if h.is_empty() { "127.0.0.1".to_string() } else { h }
            },
            bind_port: to_u16(&first_env(&["GATEWAY_BIND_PORT", "WAKE_BIND_PORT"]), 8787),
            upstream_url: first_env(&["GATEWAY_UPSTREAM_URL"]),
            public_url: first_env(&["GATEWAY_PUBLIC_URL"]),
            desktop_macs: macs,
            broadcast_addrs: broadcasts,
            desktop_ip,
            wol_port: to_u16(&first_env(&["GATEWAY_WOL_PORT", "WAKE_WOL_PORT"]), 9),
            allowed_origins: split_csv(if origins_raw.is_empty() { None } else { Some(&origins_raw) }),
            allowed_logins: split_csv(if logins_raw.is_empty() { None } else { Some(&logins_raw) }),
            require_tailscale_header: to_bool(
                &first_env(&["GATEWAY_REQUIRE_TAILSCALE_HEADER", "WAKE_REQUIRE_TAILSCALE_HEADER"]),
                true,
            ),
            gateway_token: if token_raw.is_empty() { None } else { Some(token_raw) },
            wake_on_app_open: to_bool(&first_env(&["GATEWAY_WAKE_ON_APP_OPEN"]), false),
            wake_timeout_sec: to_f64(&first_env(&["GATEWAY_WAKE_TIMEOUT_SEC"]), 90.0),
            wol_cooldown_sec: to_f64(&first_env(&["GATEWAY_WOL_COOLDOWN_SEC", "WAKE_COOLDOWN_SEC"]), 2.0),
            wol_burst_repeats: to_usize(&first_env(&["GATEWAY_WOL_BURST_REPEATS", "WAKE_BURST_REPEATS"]), 3),
            wol_burst_interval_sec: to_f64(
                &first_env(&["GATEWAY_WOL_BURST_INTERVAL_SEC", "WAKE_BURST_INTERVAL_SEC"]),
                1.2,
            ),
            wol_retry_interval_sec: to_f64(&first_env(&["GATEWAY_WOL_RETRY_INTERVAL_SEC"]), 10.0),
            health_probe_interval_sec: to_f64(&first_env(&["GATEWAY_HEALTH_PROBE_INTERVAL_SEC"]), 1.5),
            tunnel_heartbeat_timeout_sec: to_f64(
                &first_env(&["GATEWAY_TUNNEL_HEARTBEAT_TIMEOUT_SEC"]),
                HEARTBEAT_TIMEOUT_SEC,
            ),
            state_dir,
            client_dist_dir,
            ntfy_base_url: if ntfy_raw.is_empty() { None } else { Some(ntfy_raw) },
            storage_public_url: first_env(&["GATEWAY_STORAGE_PUBLIC_URL"]),
            storage_lan_url: first_env(&["GATEWAY_STORAGE_LAN_URL"]),
            storage_secret: first_env(&["GATEWAY_STORAGE_SECRET"]),
            storage_presign_ttl_sec: to_usize(&first_env(&["GATEWAY_STORAGE_PRESIGN_TTL_SEC"]), 3600) as u64,
            storage_max_upload_mb: to_usize(&first_env(&["GATEWAY_STORAGE_MAX_UPLOAD_MB"]), 500) as u64,
        }
        .normalize()
    }

    pub fn db_path(&self) -> PathBuf {
        self.state_dir.join("gateway.db")
    }

    pub fn viz_cache_dir(&self) -> PathBuf {
        self.state_dir.join("viz_cache")
    }

    pub fn upstream_ws_url(&self) -> String {
        if let Some(rest) = self.upstream_url.strip_prefix("https://") {
            format!("wss://{rest}")
        } else if let Some(rest) = self.upstream_url.strip_prefix("http://") {
            format!("ws://{rest}")
        } else {
            self.upstream_url.clone()
        }
    }
}
