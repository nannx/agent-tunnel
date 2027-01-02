use std::time::{SystemTime, UNIX_EPOCH};

use axum::http::{HeaderMap, StatusCode};
use hmac::{Hmac, Mac};
use sha2::Sha256;
use subtle::ConstantTimeEq;

use crate::config::StorageConfig;

type HmacSha256 = Hmac<Sha256>;

pub const SAFE_INLINE_MIME_TYPES: &[&str] = &[
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "image/avif",
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "audio/mpeg",
    "audio/ogg",
    "audio/wav",
    "audio/mp4",
    "audio/webm",
    "application/pdf",
];

#[derive(Debug, Clone, Default)]
pub struct PresignParams {
    pub exp: i64,
    pub max_bytes: Option<u64>,
    pub ct: String,
    pub disp: String,
    pub r#fn: String,
    pub sig: String,
}

pub fn now_unix_sec() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

pub fn canonical_string(
    method: &str,
    path: &str,
    exp: i64,
    max_bytes: Option<u64>,
    ct: &str,
    disp: &str,
    filename: &str,
) -> String {
    let mb = match max_bytes {
        Some(v) if v > 0 => v.to_string(),
        _ => String::new(),
    };
    format!(
        "{}\n{}\n{}\n{}\n{}\n{}\n{}",
        method.to_ascii_uppercase(),
        path,
        exp,
        mb,
        ct,
        disp,
        filename
    )
}

pub fn compute_signature(
    secret: &str,
    method: &str,
    path: &str,
    exp: i64,
    max_bytes: Option<u64>,
    ct: &str,
    disp: &str,
    filename: &str,
) -> String {
    let canonical = canonical_string(method, path, exp, max_bytes, ct, disp, filename);
    let mut mac =
        HmacSha256::new_from_slice(secret.as_bytes()).expect("HMAC accepts any key length");
    mac.update(canonical.as_bytes());
    hex::encode(mac.finalize().into_bytes())
}

pub fn has_control_chars(s: &str) -> bool {
    s.bytes().any(|b| b < 0x20 || b == 0x7f)
}

pub fn is_safe_inline_mime(mime: &str) -> bool {
    let essence = mime
        .split(';')
        .next()
        .unwrap_or("")
        .trim()
        .to_ascii_lowercase();
    SAFE_INLINE_MIME_TYPES.contains(&essence.as_str())
}

pub fn sanitize_header_filename(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| !c.is_control() && *c != '"' && *c != '\\' && *c != '/' && *c != ';')
        .take(160)
        .collect();
    let trimmed = cleaned.trim().trim_matches('.');
    if trimmed.is_empty() {
        "file.bin".to_string()
    } else {
        trimmed.to_string()
    }
}

pub fn constant_time_eq_str(a: &str, b: &str) -> bool {
    if a.len() != b.len() {
        return false;
    }
    bool::from(a.as_bytes().ct_eq(b.as_bytes()))
}

pub fn verify_presigned(
    cfg: &StorageConfig,
    headers: &HeaderMap,
    method: &str,
    path: &str,
    params: &PresignParams,
) -> Result<(), (StatusCode, &'static str)> {
    if cfg.secret.is_empty() {
        return Err((StatusCode::SERVICE_UNAVAILABLE, "Storage signing secret not configured"));
    }
    if has_control_chars(path)
        || has_control_chars(&params.ct)
        || has_control_chars(&params.disp)
        || has_control_chars(&params.r#fn)
    {
        return Err((StatusCode::BAD_REQUEST, "Invalid control character in signed parameter"));
    }

    if cfg.require_tailscale_header {
        let login = headers
            .get("tailscale-user-login")
            .and_then(|v| v.to_str().ok())
            .map(|s| s.trim())
            .unwrap_or("");
        if login.is_empty() {
            return Err((StatusCode::UNAUTHORIZED, "Missing Tailscale-User-Login header"));
        }
        if !cfg.allowed_logins.is_empty()
            && !cfg
                .allowed_logins
                .iter()
                .any(|allowed| allowed.eq_ignore_ascii_case(login))
        {
            return Err((StatusCode::FORBIDDEN, "Tailscale user not permitted"));
        }
    }

    let now = now_unix_sec();
    if params.exp <= now {
        return Err((StatusCode::FORBIDDEN, "Presigned URL expired"));
    }

    let expected = compute_signature(
        &cfg.secret,
        method,
        path,
        params.exp,
        params.max_bytes,
        &params.ct,
        &params.disp,
        &params.r#fn,
    );
    let provided = params.sig.trim().to_ascii_lowercase();
    if !constant_time_eq_str(&expected, &provided) {
        return Err((StatusCode::FORBIDDEN, "Invalid presigned URL signature"));
    }
    Ok(())
}

pub fn verify_admin_token(
    cfg: &StorageConfig,
    headers: &HeaderMap,
) -> Result<(), (StatusCode, &'static str)> {
    if cfg.secret.is_empty() {
        return Err((StatusCode::SERVICE_UNAVAILABLE, "Storage secret not configured"));
    }
    let tok = headers
        .get("x-storage-token")
        .and_then(|v| v.to_str().ok())
        .map(|s| s.trim())
        .unwrap_or("");
    if tok.is_empty() || !constant_time_eq_str(&cfg.secret, tok) {
        return Err((StatusCode::UNAUTHORIZED, "Invalid or missing X-Storage-Token"));
    }
    Ok(())
}
