use std::io::SeekFrom;
use std::path::Path;
use std::time::UNIX_EPOCH;

use axum::body::Body;
use axum::http::header::{
    ACCEPT_RANGES, CACHE_CONTROL, CONTENT_DISPOSITION, CONTENT_LENGTH, CONTENT_RANGE,
    CONTENT_SECURITY_POLICY, CONTENT_TYPE, ETAG, RANGE, X_CONTENT_TYPE_OPTIONS,
};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::Response;
use tokio::fs::File;
use tokio::io::{AsyncReadExt, AsyncSeekExt};
use tokio_util::io::ReaderStream;

use crate::auth::{is_safe_inline_mime, sanitize_header_filename};

const STREAM_BUF_SIZE: usize = 64 * 1024;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ByteRange {
    pub start: u64,
    pub end: u64, // inclusive
}

/// Parse a single RFC 7233 `Range: bytes=...` header value against `total_len`.
pub fn parse_single_range(header_val: &str, total_len: u64) -> Option<Result<ByteRange, ()>> {
    let trimmed = header_val.trim();
    let rest = trimmed.strip_prefix("bytes=")?;
    // Multi-range not needed for HTML5 media playback; ignore if comma-separated
    if rest.contains(',') {
        return None;
    }
    let (start_s, end_s) = rest.split_once('-')?;
    if total_len == 0 {
        return Some(Err(()));
    }

    if start_s.is_empty() {
        // Suffix range: bytes=-500
        let suffix: u64 = end_s.trim().parse().ok()?;
        if suffix == 0 {
            return Some(Err(()));
        }
        let start = total_len.saturating_sub(suffix);
        return Some(Ok(ByteRange {
            start,
            end: total_len - 1,
        }));
    }

    let start: u64 = start_s.trim().parse().ok()?;
    if start >= total_len {
        return Some(Err(()));
    }
    let end = if end_s.trim().is_empty() {
        total_len - 1
    } else {
        let parsed: u64 = end_s.trim().parse().ok()?;
        if parsed < start {
            return Some(Err(()));
        }
        parsed.min(total_len - 1)
    };
    Some(Ok(ByteRange { start, end }))
}

pub async fn serve_file_with_range(
    path: &Path,
    req_headers: &HeaderMap,
    head_only: bool,
    requested_ct: &str,
    requested_disp: &str,
    requested_fn: &str,
) -> Response {
    let Ok(mut file) = File::open(path).await else {
        return Response::builder()
            .status(StatusCode::NOT_FOUND)
            .body(Body::from("Blob not found"))
            .unwrap();
    };
    let Ok(meta) = file.metadata().await else {
        return Response::builder()
            .status(StatusCode::INTERNAL_SERVER_ERROR)
            .body(Body::from("Failed to stat blob"))
            .unwrap();
    };
    let total_len = meta.len();
    let mtime_ms = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_millis())
        .unwrap_or(0);
    let etag = format!("\"{total_len}-{mtime_ms}\"");

    // Determine safe Content-Type & Content-Disposition (defense in depth against stored XSS)
    let ct = if requested_ct.trim().is_empty() {
        "application/octet-stream".to_string()
    } else {
        requested_ct.trim().to_string()
    };
    let safe_inline = is_safe_inline_mime(&ct);
    let want_inline = requested_disp.eq_ignore_ascii_case("inline") && safe_inline;
    let safe_name = sanitize_header_filename(requested_fn);
    let disp_header = if want_inline {
        format!("inline; filename=\"{safe_name}\"")
    } else {
        format!("attachment; filename=\"{safe_name}\"")
    };

    let range_hdr = req_headers
        .get(RANGE)
        .and_then(|v| v.to_str().ok());

    let (status, start, len, content_range) = match range_hdr.and_then(|h| parse_single_range(h, total_len)) {
        Some(Ok(r)) => {
            let slice_len = r.end - r.start + 1;
            (
                StatusCode::PARTIAL_CONTENT,
                r.start,
                slice_len,
                Some(format!("bytes {}-{}/{total_len}", r.start, r.end)),
            )
        }
        Some(Err(())) => {
            return Response::builder()
                .status(StatusCode::RANGE_NOT_SATISFIABLE)
                .header(CONTENT_RANGE, format!("bytes */{total_len}"))
                .header(ACCEPT_RANGES, "bytes")
                .body(Body::empty())
                .unwrap();
        }
        None => (StatusCode::OK, 0, total_len, None),
    };

    let mut builder = Response::builder()
        .status(status)
        .header(ACCEPT_RANGES, "bytes")
        .header(CONTENT_LENGTH, len.to_string())
        .header(
            CONTENT_TYPE,
            HeaderValue::from_str(&ct)
                .unwrap_or_else(|_| HeaderValue::from_static("application/octet-stream")),
        )
        .header(
            CONTENT_DISPOSITION,
            HeaderValue::from_str(&disp_header)
                .unwrap_or_else(|_| HeaderValue::from_static("attachment")),
        )
        .header(X_CONTENT_TYPE_OPTIONS, "nosniff")
        .header(CACHE_CONTROL, "private, max-age=3600")
        .header(ETAG, etag);

    if !safe_inline {
        builder = builder.header(CONTENT_SECURITY_POLICY, "default-src 'none'; sandbox");
    }
    if let Some(cr) = content_range {
        builder = builder.header(CONTENT_RANGE, cr);
    }

    if head_only {
        return builder.body(Body::empty()).unwrap();
    }

    if start > 0 && file.seek(SeekFrom::Start(start)).await.is_err() {
        return Response::builder()
            .status(StatusCode::INTERNAL_SERVER_ERROR)
            .body(Body::from("Failed to seek blob"))
            .unwrap();
    }

    let reader = file.take(len);
    let stream = ReaderStream::with_capacity(reader, STREAM_BUF_SIZE);
    builder.body(Body::from_stream(stream)).unwrap()
}
