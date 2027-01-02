use std::sync::Arc;

use axum::body::Body;
use axum::extract::{Path, Query, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde::Deserialize;
use serde_json::json;

use crate::auth::{verify_admin_token, verify_presigned, PresignParams};
use crate::config::StorageConfig;
use crate::range::serve_file_with_range;
use crate::store::{DiskStore, StoreError};

#[derive(Clone)]
pub struct AppState {
    pub cfg: Arc<StorageConfig>,
    pub store: Arc<DiskStore>,
}

#[derive(Debug, Deserialize, Default)]
pub struct PresignQuery {
    #[serde(default)]
    pub exp: i64,
    #[serde(default)]
    pub max_bytes: Option<u64>,
    #[serde(default)]
    pub ct: String,
    #[serde(default)]
    pub disp: String,
    #[serde(default, rename = "fn")]
    pub filename: String,
    #[serde(default)]
    pub sig: String,
}

impl From<PresignQuery> for PresignParams {
    fn from(q: PresignQuery) -> Self {
        Self {
            exp: q.exp,
            max_bytes: q.max_bytes,
            ct: q.ct,
            disp: q.disp,
            r#fn: q.filename,
            sig: q.sig,
        }
    }
}

fn json_err(status: StatusCode, msg: impl Into<String>) -> Response {
    (status, Json(json!({ "detail": msg.into() }))).into_response()
}

fn store_err_response(err: StoreError) -> Response {
    match err {
        StoreError::BadPath(m) => json_err(StatusCode::BAD_REQUEST, m),
        StoreError::PayloadTooLarge(limit) => json_err(
            StatusCode::PAYLOAD_TOO_LARGE,
            format!("Upload exceeds max_bytes limit ({limit})"),
        ),
        StoreError::OffsetMismatch { expected, provided } => Response::builder()
            .status(StatusCode::CONFLICT)
            .header("upload-offset", expected.to_string())
            .header("content-type", "application/json")
            .body(Body::from(
                json!({
                    "detail": format!("Upload-Offset mismatch: expected {expected}, got {provided}"),
                    "expected_offset": expected
                })
                .to_string(),
            ))
            .unwrap(),
        StoreError::NotFound => json_err(StatusCode::NOT_FOUND, "Blob not found"),
        StoreError::Io(e) => json_err(StatusCode::INTERNAL_SERVER_ERROR, format!("Storage I/O error: {e}")),
    }
}

pub async fn healthz(State(state): State<AppState>) -> Response {
    let store = Arc::clone(&state.store);
    let max_disk = state.cfg.max_disk_bytes;
    let health = tokio::task::spawn_blocking(move || store.compute_health_sync(max_disk))
        .await
        .unwrap_or_else(|_| crate::store::StorageHealth {
            status: "ok",
            disk_used_bytes: 0,
            sessions_count: 0,
            max_disk_bytes: max_disk,
        });
    (StatusCode::OK, Json(health)).into_response()
}

pub async fn put_blob_presigned(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    Query(query): Query<PresignQuery>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let path = format!("/v1/blobs/{session_id}/{bucket}/{media_id}");
    let params: PresignParams = query.into();
    if let Err((code, msg)) = verify_presigned(&state.cfg, &headers, "PUT", &path, &params) {
        return json_err(code, msg);
    }
    let cap = match params.max_bytes {
        Some(v) if v > 0 => v.min(state.cfg.max_upload_bytes),
        _ => state.cfg.max_upload_bytes,
    };
    match state
        .store
        .put_stream(&session_id, &bucket, &media_id, body, cap)
        .await
    {
        Ok(info) => (StatusCode::CREATED, Json(info)).into_response(),
        Err(e) => store_err_response(e),
    }
}

pub async fn head_upload_presigned(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    Query(query): Query<PresignQuery>,
    headers: HeaderMap,
) -> Response {
    let path = format!("/v1/uploads/{session_id}/{bucket}/{media_id}");
    let params: PresignParams = query.into();
    if let Err((code, msg)) = verify_presigned(&state.cfg, &headers, "HEAD", &path, &params) {
        return json_err(code, msg);
    }
    match state.store.upload_offset(&session_id, &bucket, &media_id).await {
        Ok(offset) => Response::builder()
            .status(StatusCode::NO_CONTENT)
            .header("upload-offset", offset.to_string())
            .header("cache-control", "no-store")
            .body(Body::empty())
            .unwrap(),
        Err(e) => store_err_response(e),
    }
}

pub async fn patch_upload_presigned(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    Query(query): Query<PresignQuery>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    let path = format!("/v1/uploads/{session_id}/{bucket}/{media_id}");
    let params: PresignParams = query.into();
    if let Err((code, msg)) = verify_presigned(&state.cfg, &headers, "PATCH", &path, &params) {
        return json_err(code, msg);
    }
    let Some(offset) = headers
        .get("upload-offset")
        .and_then(|v| v.to_str().ok())
        .and_then(|s| s.trim().parse::<u64>().ok())
    else {
        return json_err(StatusCode::BAD_REQUEST, "Missing or invalid Upload-Offset header");
    };
    let cap = match params.max_bytes {
        Some(v) if v > 0 => v.min(state.cfg.max_upload_bytes),
        _ => state.cfg.max_upload_bytes,
    };
    match state
        .store
        .append_chunk(&session_id, &bucket, &media_id, offset, body, cap)
        .await
    {
        Ok(new_offset) => Response::builder()
            .status(StatusCode::NO_CONTENT)
            .header("upload-offset", new_offset.to_string())
            .body(Body::empty())
            .unwrap(),
        Err(e) => store_err_response(e),
    }
}

pub async fn complete_upload_presigned(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    Query(query): Query<PresignQuery>,
    headers: HeaderMap,
) -> Response {
    let path = format!("/v1/uploads/{session_id}/{bucket}/{media_id}/complete");
    let params: PresignParams = query.into();
    if let Err((code, msg)) = verify_presigned(&state.cfg, &headers, "POST", &path, &params) {
        return json_err(code, msg);
    }
    match state
        .store
        .complete_upload(&session_id, &bucket, &media_id)
        .await
    {
        Ok(info) => (StatusCode::CREATED, Json(info)).into_response(),
        Err(e) => store_err_response(e),
    }
}

pub async fn get_blob_presigned(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    Query(query): Query<PresignQuery>,
    headers: HeaderMap,
) -> Response {
    serve_presigned_blob(state, session_id, bucket, media_id, query, headers, false).await
}

pub async fn head_blob_presigned(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    Query(query): Query<PresignQuery>,
    headers: HeaderMap,
) -> Response {
    serve_presigned_blob(state, session_id, bucket, media_id, query, headers, true).await
}

async fn serve_presigned_blob(
    state: AppState,
    session_id: String,
    bucket: String,
    media_id: String,
    query: PresignQuery,
    headers: HeaderMap,
    head_only: bool,
) -> Response {
    let path = format!("/v1/blobs/{session_id}/{bucket}/{media_id}");
    let params: PresignParams = query.into();
    // Allow GET-signed URLs to also answer HEAD requests (standard browser/video-player behavior)
    let verify_res = verify_presigned(&state.cfg, &headers, "GET", &path, &params).or_else(|e| {
        if head_only {
            verify_presigned(&state.cfg, &headers, "HEAD", &path, &params)
        } else {
            Err(e)
        }
    });
    if let Err((code, msg)) = verify_res {
        return json_err(code, msg);
    }
    let file_path = match state.store.blob_path(&session_id, &bucket, &media_id) {
        Ok(p) => p,
        Err(e) => return store_err_response(e),
    };
    serve_file_with_range(
        &file_path,
        &headers,
        head_only,
        &params.ct,
        &params.disp,
        &params.r#fn,
    )
    .await
}

// ---------------------------------------------------------------------------
// Admin LAN / Server Endpoints (X-Storage-Token)
// ---------------------------------------------------------------------------

pub async fn admin_put_blob(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    headers: HeaderMap,
    body: Body,
) -> Response {
    if let Err((code, msg)) = verify_admin_token(&state.cfg, &headers) {
        return json_err(code, msg);
    }
    match state
        .store
        .put_stream(
            &session_id,
            &bucket,
            &media_id,
            body,
            state.cfg.max_upload_bytes,
        )
        .await
    {
        Ok(info) => (StatusCode::CREATED, Json(info)).into_response(),
        Err(e) => store_err_response(e),
    }
}

pub async fn admin_get_blob(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    headers: HeaderMap,
) -> Response {
    if let Err((code, msg)) = verify_admin_token(&state.cfg, &headers) {
        return json_err(code, msg);
    }
    let file_path = match state.store.blob_path(&session_id, &bucket, &media_id) {
        Ok(p) => p,
        Err(e) => return store_err_response(e),
    };
    serve_file_with_range(
        &file_path,
        &headers,
        false,
        "application/octet-stream",
        "attachment",
        &media_id,
    )
    .await
}

pub async fn admin_delete_blob(
    State(state): State<AppState>,
    Path((session_id, bucket, media_id)): Path<(String, String, String)>,
    headers: HeaderMap,
) -> Response {
    if let Err((code, msg)) = verify_admin_token(&state.cfg, &headers) {
        return json_err(code, msg);
    }
    match state.store.delete_blob(&session_id, &bucket, &media_id).await {
        Ok(deleted) => (StatusCode::OK, Json(json!({ "ok": true, "deleted": deleted }))).into_response(),
        Err(e) => store_err_response(e),
    }
}

pub async fn admin_delete_session(
    State(state): State<AppState>,
    Path(session_id): Path<String>,
    headers: HeaderMap,
) -> Response {
    if let Err((code, msg)) = verify_admin_token(&state.cfg, &headers) {
        return json_err(code, msg);
    }
    match state.store.delete_session(&session_id).await {
        Ok(deleted) => (StatusCode::OK, Json(json!({ "ok": true, "deleted": deleted }))).into_response(),
        Err(e) => store_err_response(e),
    }
}

pub fn exposed_cors_headers() -> Vec<axum::http::HeaderName> {
    vec![
        axum::http::header::ACCEPT_RANGES,
        axum::http::header::CONTENT_RANGE,
        axum::http::header::CONTENT_LENGTH,
        axum::http::header::ETAG,
        axum::http::HeaderName::from_static("upload-offset"),
    ]
}

pub fn parse_allowed_origins(origins: &[String]) -> Vec<HeaderValue> {
    origins
        .iter()
        .filter_map(|o| HeaderValue::from_str(o).ok())
        .collect()
}
