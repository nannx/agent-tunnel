//! Stateless HMAC-SHA256 Storage URL presigner matching `protocol/storage_presign.json`.

use std::time::{SystemTime, UNIX_EPOCH};

use hmac::{Hmac, Mac};
use serde_json::{json, Map, Value};
use sha2::Sha256;
use uuid::Uuid;

type HmacSha256 = Hmac<Sha256>;

pub const DEFAULT_CHUNK_BYTES: u64 = 4 * 1024 * 1024;
pub const SINGLE_PUT_MAX_BYTES: u64 = 16 * 1024 * 1024;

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

fn now_unix_sec() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs() as i64)
        .unwrap_or(0)
}

pub fn origin_of(url: &str) -> String {
    let trimmed = url.trim();
    let Some(idx) = trimmed.find("://") else {
        return String::new();
    };
    let scheme = &trimmed[..idx];
    if !matches!(scheme, "http" | "https") {
        return String::new();
    }
    let after = &trimmed[idx + 3..];
    let host_port = after.split('/').next().unwrap_or("");
    if host_port.is_empty() {
        String::new()
    } else {
        format!("{scheme}://{host_port}")
    }
}

pub fn build_visualize_csp(storage_public_url: &str) -> String {
    let stg = origin_of(storage_public_url);
    let extra = if stg.is_empty() {
        String::new()
    } else {
        format!(" {stg}")
    };
    format!(
        "default-src 'self' 'unsafe-inline' data: blob:{extra}; \
         script-src 'self' 'unsafe-inline'; \
         style-src 'self' 'unsafe-inline'; \
         connect-src 'self'{extra}; \
         img-src 'self' data: blob:{extra}; \
         media-src 'self' data: blob:{extra}; \
         font-src 'self' data:; \
         frame-ancestors 'self'"
    )
}

pub fn is_safe_segment(raw: &str) -> bool {
    !raw.is_empty()
        && raw.len() <= 128
        && !raw.starts_with('.')
        && raw
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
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

pub fn sanitize_filename(raw: &str) -> String {
    let cleaned: String = raw
        .chars()
        .filter(|c| !c.is_control() && !matches!(*c, '"' | '\\' | '/' | ';' | '?'))
        .take(160)
        .collect();
    let trimmed = cleaned.trim().trim_matches('.');
    if trimmed.is_empty() {
        "file.bin".to_string()
    } else {
        trimmed.to_string()
    }
}

fn percent_encode(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for b in raw.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b'~') {
            out.push(b as char);
        } else {
            out.push_str(&format!("%{b:02X}"));
        }
    }
    out
}

#[allow(clippy::too_many_arguments)]
pub fn compute_signature(
    secret: &str,
    method: &str,
    path: &str,
    exp: i64,
    max_bytes: u64,
    ct: &str,
    disp: &str,
    filename: &str,
) -> String {
    let mb = if max_bytes > 0 {
        max_bytes.to_string()
    } else {
        String::new()
    };
    let canonical = format!(
        "{}\n{}\n{}\n{}\n{}\n{}\n{}",
        method.to_ascii_uppercase(),
        path,
        exp,
        mb,
        ct,
        disp,
        filename
    );
    let mut mac =
        HmacSha256::new_from_slice(secret.as_bytes()).expect("HMAC accepts any key length");
    mac.update(canonical.as_bytes());
    hex::encode(mac.finalize().into_bytes())
}

#[allow(clippy::too_many_arguments)]
fn signed_url(
    public_url: &str,
    secret: &str,
    method: &str,
    path: &str,
    exp: i64,
    max_bytes: u64,
    ct: &str,
    disp: &str,
    filename: &str,
) -> String {
    let sig = compute_signature(secret, method, path, exp, max_bytes, ct, disp, filename);
    let mut qs = format!("exp={exp}");
    if max_bytes > 0 {
        qs.push_str(&format!("&max_bytes={max_bytes}"));
    }
    if !ct.is_empty() {
        qs.push_str(&format!("&ct={}", percent_encode(ct)));
    }
    if !disp.is_empty() {
        qs.push_str(&format!("&disp={}", percent_encode(disp)));
    }
    if !filename.is_empty() {
        qs.push_str(&format!("&fn={}", percent_encode(filename)));
    }
    qs.push_str(&format!("&sig={sig}"));
    format!("{}{path}?{qs}", public_url.trim_end_matches('/'))
}

#[allow(clippy::too_many_arguments)]
pub fn presign_upload(
    public_url: &str,
    secret: &str,
    session_id: &str,
    filename: &str,
    size_bytes: u64,
    max_upload_bytes: u64,
    ttl_sec: u64,
    explicit_media_id: Option<&str>,
    force_chunked: bool,
) -> Result<Value, String> {
    if !is_safe_segment(session_id) {
        return Err("Invalid session_id".to_string());
    }
    let media_id = match explicit_media_id.filter(|s| !s.is_empty()) {
        Some(m) => {
            if !is_safe_segment(m) {
                return Err("Invalid media_id".to_string());
            }
            m.to_string()
        }
        None => format!("med_{}", &Uuid::new_v4().simple().to_string()[..12]),
    };
    if size_bytes > max_upload_bytes {
        return Err(format!(
            "File size ({size_bytes}) exceeds max upload limit ({max_upload_bytes})"
        ));
    }
    let safe_name = sanitize_filename(filename);
    let exp = now_unix_sec() + (ttl_sec.max(60) as i64);
    let cap = if size_bytes > 0 {
        size_bytes
    } else {
        max_upload_bytes
    };
    let use_chunked = force_chunked || size_bytes == 0 || size_bytes > SINGLE_PUT_MAX_BYTES;

    if !use_chunked {
        let path = format!("/v1/blobs/{session_id}/in/{media_id}");
        let upload_url = signed_url(public_url, secret, "PUT", &path, exp, cap, "", "", "");
        return Ok(json!({
            "media_id": media_id,
            "session_id": session_id,
            "bucket": "in",
            "filename": safe_name,
            "mode": "put",
            "upload_url": upload_url,
            "chunk_size": DEFAULT_CHUNK_BYTES,
            "max_bytes": cap,
            "exp": exp,
        }));
    }

    let up_path = format!("/v1/uploads/{session_id}/in/{media_id}");
    let comp_path = format!("/v1/uploads/{session_id}/in/{media_id}/complete");
    Ok(json!({
        "media_id": media_id,
        "session_id": session_id,
        "bucket": "in",
        "filename": safe_name,
        "mode": "chunked",
        "upload_url": signed_url(public_url, secret, "PATCH", &up_path, exp, cap, "", "", ""),
        "head_url": signed_url(public_url, secret, "HEAD", &up_path, exp, 0, "", "", ""),
        "complete_url": signed_url(public_url, secret, "POST", &comp_path, exp, 0, "", "", ""),
        "chunk_size": DEFAULT_CHUNK_BYTES,
        "max_bytes": cap,
        "exp": exp,
    }))
}

#[allow(clippy::too_many_arguments)]
pub fn presign_blob_get(
    public_url: &str,
    secret: &str,
    session_id: &str,
    bucket: &str,
    media_id: &str,
    ct: &str,
    disp: &str,
    filename: &str,
    ttl_sec: u64,
) -> String {
    let exp = now_unix_sec() + (ttl_sec.max(60) as i64);
    let path = format!("/v1/blobs/{session_id}/{bucket}/{media_id}");
    let safe_fn = sanitize_filename(filename);
    let eff_ct = if ct.is_empty() {
        "application/octet-stream"
    } else {
        ct
    };
    let eff_disp = if disp.eq_ignore_ascii_case("inline") && is_safe_inline_mime(eff_ct) {
        "inline"
    } else {
        "attachment"
    };
    signed_url(
        public_url, secret, "GET", &path, exp, 0, eff_ct, eff_disp, &safe_fn,
    )
}

pub fn hydrate_media_item(
    item: &Value,
    public_url: &str,
    secret: &str,
    session_id: &str,
    ttl_sec: u64,
) -> Value {
    if public_url.is_empty() || secret.is_empty() {
        return item.clone();
    }
    let Some(obj) = item.as_object() else {
        return item.clone();
    };
    let mid = obj
        .get("media_id")
        .or_else(|| obj.get("id"))
        .and_then(|v| v.as_str())
        .map(str::trim)
        .unwrap_or("");
    if !is_safe_segment(mid) {
        return item.clone();
    }
    let sid = obj
        .get("session_id")
        .and_then(|v| v.as_str())
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(session_id);
    if !is_safe_segment(sid) {
        return item.clone();
    }
    let direction = obj.get("direction").and_then(|v| v.as_str()).unwrap_or("");
    let bucket_raw = obj
        .get("bucket")
        .and_then(|v| v.as_str())
        .unwrap_or(if direction == "output" { "out" } else { "in" });
    let bucket = if matches!(bucket_raw, "in" | "out" | "derived") {
        bucket_raw
    } else {
        "in"
    };
    let filename = sanitize_filename(
        obj.get("filename")
            .and_then(|v| v.as_str())
            .unwrap_or(&format!("{mid}.bin")),
    );
    let mime = obj
        .get("mime_type")
        .and_then(|v| v.as_str())
        .unwrap_or("application/octet-stream");
    let kind = obj.get("kind").and_then(|v| v.as_str()).unwrap_or("file");
    let has_web = obj
        .get("has_web_video")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let has_thumb = obj
        .get("has_thumb")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let has_poster = obj
        .get("has_poster")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);

    let mut out: Map<String, Value> = obj.clone();
    let main_url = if has_web {
        let web_fn = if filename.to_ascii_lowercase().ends_with(".mp4") {
            filename.clone()
        } else {
            format!("{filename}.mp4")
        };
        presign_blob_get(
            public_url,
            secret,
            sid,
            "derived",
            &format!("{mid}.web"),
            "video/mp4",
            "inline",
            &web_fn,
            ttl_sec,
        )
    } else {
        presign_blob_get(
            public_url,
            secret,
            sid,
            bucket,
            mid,
            mime,
            if is_safe_inline_mime(mime) {
                "inline"
            } else {
                "attachment"
            },
            &filename,
            ttl_sec,
        )
    };
    let download_url = presign_blob_get(
        public_url,
        secret,
        sid,
        bucket,
        mid,
        mime,
        "attachment",
        &filename,
        ttl_sec,
    );
    out.insert("url".to_string(), Value::String(main_url.clone()));
    out.insert("download_url".to_string(), Value::String(download_url));

    if has_thumb {
        let thumb_url = presign_blob_get(
            public_url,
            secret,
            sid,
            "derived",
            &format!("{mid}.thumb"),
            "image/webp",
            "inline",
            &format!("{mid}.webp"),
            ttl_sec,
        );
        out.insert("thumb_url".to_string(), Value::String(thumb_url));
    } else if kind == "image" && is_safe_inline_mime(mime) {
        out.insert("thumb_url".to_string(), Value::String(main_url));
    }

    if has_poster {
        let poster_url = presign_blob_get(
            public_url,
            secret,
            sid,
            "derived",
            &format!("{mid}.poster"),
            "image/webp",
            "inline",
            &format!("{mid}.poster.webp"),
            ttl_sec,
        );
        out.insert("poster_url".to_string(), Value::String(poster_url));
    }

    Value::Object(out)
}

pub fn hydrate_payload_media(
    payload: &Value,
    public_url: &str,
    secret: &str,
    session_id: &str,
    ttl_sec: u64,
) -> Value {
    if public_url.is_empty() || secret.is_empty() {
        return payload.clone();
    }
    let Some(obj) = payload.as_object() else {
        return payload.clone();
    };
    let sid = obj
        .get("session_id")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or(session_id);
    let mut out = obj.clone();
    for key in ["attachments", "media"] {
        if let Some(val) = obj.get(key) {
            if let Some(arr) = val.as_array() {
                let mapped: Vec<Value> = arr
                    .iter()
                    .map(|it| hydrate_media_item(it, public_url, secret, sid, ttl_sec))
                    .collect();
                out.insert(key.to_string(), Value::Array(mapped));
            } else if val.is_object() {
                out.insert(
                    key.to_string(),
                    hydrate_media_item(val, public_url, secret, sid, ttl_sec),
                );
            }
        }
    }
    if let Some(raw) = obj.get("raw_payload") {
        if raw.is_object() {
            out.insert(
                "raw_payload".to_string(),
                hydrate_payload_media(raw, public_url, secret, sid, ttl_sec),
            );
        }
    }
    Value::Object(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn golden_presign_vectors_match_protocol() {
        let proto = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("../../protocol/storage_presign.json");
        let doc: Value =
            serde_json::from_str(&std::fs::read_to_string(proto).unwrap()).unwrap();
        let secret = doc["golden_vectors"]["secret"].as_str().unwrap();
        for case in doc["golden_vectors"]["cases"].as_array().unwrap() {
            let got = compute_signature(
                secret,
                case["method"].as_str().unwrap(),
                case["path"].as_str().unwrap(),
                case["exp"].as_i64().unwrap(),
                case["max_bytes"].as_u64().unwrap_or(0),
                case["ct"].as_str().unwrap(),
                case["disp"].as_str().unwrap(),
                case["fn"].as_str().unwrap(),
            );
            assert_eq!(got, case["sig"].as_str().unwrap(), "case {}", case["name"]);
        }
    }
}
