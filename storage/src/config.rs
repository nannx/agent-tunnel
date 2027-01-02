use std::env;
use std::path::PathBuf;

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

fn split_csv(val: &str) -> Vec<String> {
    val.split(',')
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .collect()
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

fn to_u64(val: &str, default: u64) -> u64 {
    if val.is_empty() {
        return default;
    }
    val.parse().unwrap_or(default)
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

fn default_data_dir() -> PathBuf {
    let home = env::var("HOME").unwrap_or_else(|_| ".".to_string());
    PathBuf::from(home)
        .join(".local")
        .join("state")
        .join("agent-tunnel-storage")
}

#[derive(Debug, Clone)]
pub struct StorageConfig {
    pub bind_host: String,
    pub bind_port: u16,
    pub data_dir: PathBuf,
    pub secret: String,
    pub allowed_origins: Vec<String>,
    pub allowed_logins: Vec<String>,
    pub require_tailscale_header: bool,
    pub max_upload_bytes: u64,
    pub max_disk_bytes: u64,
    pub orphan_upload_ttl_sec: u64,
}

impl Default for StorageConfig {
    fn default() -> Self {
        Self {
            bind_host: "127.0.0.1".to_string(),
            bind_port: 8788,
            data_dir: default_data_dir(),
            secret: String::new(),
            allowed_origins: Vec::new(),
            allowed_logins: Vec::new(),
            require_tailscale_header: false,
            max_upload_bytes: 500 * 1024 * 1024,
            max_disk_bytes: 100 * 1024 * 1024 * 1024,
            orphan_upload_ttl_sec: 24 * 3600,
        }
    }
}

impl StorageConfig {
    pub fn from_env() -> Self {
        let mut cfg = Self::default();
        let bind_host = first_env(&["STORAGE_BIND_HOST"]);
        if !bind_host.is_empty() {
            cfg.bind_host = bind_host;
        }
        cfg.bind_port = to_u16(&first_env(&["STORAGE_BIND_PORT"]), cfg.bind_port);

        let data_dir = first_env(&["STORAGE_DATA_DIR"]);
        if !data_dir.is_empty() {
            cfg.data_dir = expand_tilde(&data_dir);
        }

        cfg.secret = first_env(&["STORAGE_SECRET"]);
        cfg.allowed_origins = split_csv(&first_env(&["STORAGE_ALLOWED_ORIGINS"]));
        cfg.allowed_logins = split_csv(&first_env(&["STORAGE_ALLOWED_LOGINS"]));
        cfg.require_tailscale_header = to_bool(
            &first_env(&["STORAGE_REQUIRE_TAILSCALE_HEADER"]),
            cfg.require_tailscale_header,
        );

        let max_mb = to_u64(&first_env(&["STORAGE_MAX_UPLOAD_MB"]), 500).max(1);
        cfg.max_upload_bytes = max_mb.saturating_mul(1024 * 1024);

        let max_gb = to_u64(&first_env(&["STORAGE_MAX_DISK_GB"]), 100);
        cfg.max_disk_bytes = max_gb.saturating_mul(1024 * 1024 * 1024);

        let orphan_hours = to_u64(&first_env(&["STORAGE_ORPHAN_UPLOAD_TTL_HOURS"]), 24).max(1);
        cfg.orphan_upload_ttl_sec = orphan_hours.saturating_mul(3600);

        cfg
    }
}
