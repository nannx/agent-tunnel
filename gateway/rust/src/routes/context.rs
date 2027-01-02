use std::collections::HashMap;
use std::sync::Arc;

use axum::body::Body;
use axum::http::header::{HeaderName, HeaderValue};
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};
use uuid::Uuid;

use crate::auth::{AuthError, GatewayAuth};
use crate::config::GatewayConfig;
use crate::outbox::OutboxDrainer;
use crate::presign::{build_visualize_csp, hydrate_payload_media};
use crate::replicator::UpstreamReplicator;
use crate::store::GatewayStore;
use crate::transport::UpstreamTransport;
use crate::tunnel::{UpstreamResponse, WorkerTunnel};
use crate::worker_fsm::WorkerLifecycleManager;

pub const VISUALIZE_CSP: &str = "default-src 'self' 'unsafe-inline' data: blob:; \
    script-src 'self' 'unsafe-inline'; \
    style-src 'self' 'unsafe-inline'; \
    connect-src 'self'; \
    img-src 'self' data: blob:; \
    font-src 'self' data:; \
    frame-ancestors 'self'";

const HOP_BY_HOP_HEADERS: &[&str] = &[
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "content-length",
    "host",
];

#[derive(Clone)]
pub struct GatewayContext {
    pub cfg: GatewayConfig,
    pub store: Arc<GatewayStore>,
    pub auth: GatewayAuth,
    pub worker_tunnel: Arc<WorkerTunnel>,
    pub transport: Arc<UpstreamTransport>,
    pub worker_fsm: Arc<WorkerLifecycleManager>,
    pub replicator: Arc<UpstreamReplicator>,
    pub outbox: Arc<OutboxDrainer>,
}

pub fn auth_error_response(err: AuthError) -> Response {
    (err.status, Json(json!({ "detail": err.detail }))).into_response()
}

pub fn json_error(status: StatusCode, detail: &str) -> Response {
    (status, Json(json!({ "detail": detail }))).into_response()
}

/// Strictly validate path identifier parameters (`session_id`, `gate_id`, `schedule_id`)
/// before interpolating them into upstream URLs carrying `X-Gateway-Token`.
#[allow(clippy::result_large_err)]
pub fn validate_path_id(id: &str) -> Result<(), Response> {
    if id.is_empty()
        || id == "."
        || id == ".."
        || id.len() > 128
        || id.bytes().any(|b| {
            b < 0x20
                || b == 0x7f
                || matches!(b, b'/' | b'\\' | b'?' | b'#' | b'%' | b' ' | b'\t')
        })
    {
        return Err(json_error(StatusCode::BAD_REQUEST, "Invalid path identifier"));
    }
    Ok(())
}

/// Strictly validate relative subpaths for `/preview/{session_id}/{*subpath}`.
#[allow(clippy::result_large_err)]
pub fn validate_preview_subpath(subpath: &str) -> Result<(), Response> {
    if subpath.bytes().any(|b| b < 0x20 || b == 0x7f || matches!(b, b'\\' | b'?' | b'#')) {
        return Err(json_error(StatusCode::BAD_REQUEST, "Invalid preview subpath"));
    }
    if subpath.split('/').any(|seg| seg == "..") {
        return Err(json_error(StatusCode::BAD_REQUEST, "Invalid preview subpath"));
    }
    Ok(())
}

pub fn sanitize_power_payload(power_obj: Value) -> Value {
    match power_obj {
        Value::Object(mut map) => {
            if map.contains_key("wake_service_token") {
                map.insert("wake_service_token".to_string(), Value::Null);
            }
            Value::Object(map)
        }
        other => other,
    }
}

pub fn parse_json_object_or_empty(bytes: &[u8]) -> Value {
    match serde_json::from_slice::<Value>(bytes) {
        Ok(v @ Value::Object(_)) => v,
        _ => json!({}),
    }
}

impl GatewayContext {
    #[allow(clippy::result_large_err)]
    pub fn verify_client(&self, headers: &HeaderMap) -> Result<String, Response> {
        self.auth
            .check_client_headers(headers)
            .map_err(auth_error_response)
    }

    #[allow(clippy::result_large_err)]
    pub fn verify_worker(&self, headers: &HeaderMap) -> Result<String, Response> {
        self.auth
            .check_worker_headers(headers)
            .map_err(auth_error_response)
    }

    pub fn is_online(&self) -> bool {
        self.worker_fsm.is_online()
    }

    pub fn storage_configured(&self) -> bool {
        !self.cfg.storage_public_url.is_empty() && !self.cfg.storage_secret.is_empty()
    }

    pub fn visualize_csp(&self) -> String {
        build_visualize_csp(&self.cfg.storage_public_url)
    }

    pub fn hydrate_media_value(&self, session_id: &str, val: &Value) -> Value {
        if !self.storage_configured() {
            return val.clone();
        }
        hydrate_payload_media(
            val,
            &self.cfg.storage_public_url,
            &self.cfg.storage_secret,
            session_id,
            self.cfg.storage_presign_ttl_sec,
        )
    }

    pub fn to_response(resp: UpstreamResponse) -> Response {
        let status = StatusCode::from_u16(resp.status).unwrap_or(StatusCode::BAD_GATEWAY);
        let mut builder = Response::builder().status(status);
        for (k, v) in resp.headers {
            let lower = k.to_ascii_lowercase();
            if HOP_BY_HOP_HEADERS.contains(&lower.as_str()) {
                continue;
            }
            if let (Ok(hn), Ok(hv)) = (
                HeaderName::from_bytes(k.as_bytes()),
                HeaderValue::from_str(&v),
            ) {
                builder = builder.header(hn, hv);
            }
        }
        builder
            .body(Body::from(resp.body))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
    }

    pub fn forwarded_request_headers(headers: &HeaderMap) -> HashMap<String, String> {
        let mut out = HashMap::new();
        for key in ["content-type", "accept", "x-idempotency-key"] {
            if let Some(val) = headers.get(key).and_then(|v| v.to_str().ok()) {
                if !val.is_empty() {
                    out.insert(key.to_string(), val.to_string());
                }
            }
        }
        out
    }

    pub fn header_idempotency_key(headers: &HeaderMap) -> Option<String> {
        headers
            .get("x-idempotency-key")
            .and_then(|v| v.to_str().ok())
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .map(|s| s.to_string())
    }

    pub async fn cached_session_collections(&self, session_id: &str) -> (Vec<Value>, Vec<Value>) {
        let Some(fleet_meta) = self.store.get_meta("fleet").await else {
            return (Vec::new(), Vec::new());
        };
        let gates = fleet_meta
            .get("pending_gates")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter(|g| g.get("session_id").and_then(|s| s.as_str()) == Some(session_id))
                    .cloned()
                    .collect()
            })
            .unwrap_or_default();
        let schedules = fleet_meta
            .get("pending_schedules")
            .and_then(|v| v.as_array())
            .map(|arr| {
                arr.iter()
                    .filter(|s| s.get("session_id").and_then(|x| x.as_str()) == Some(session_id))
                    .cloned()
                    .collect()
            })
            .unwrap_or_default();
        (gates, schedules)
    }

    pub async fn try_upstream_get(
        &self,
        path: &str,
        query_string: &str,
        timeout_sec: f64,
        mark_sleeping_reason: Option<&str>,
    ) -> Option<UpstreamResponse> {
        if !self.is_online() {
            return None;
        }
        match self
            .transport
            .request_bytes("GET", path, query_string, None, Vec::new(), timeout_sec)
            .await
        {
            Ok(resp) => {
                if matches!(resp.status, 502 | 503 | 504) {
                    if let Some(reason) = mark_sleeping_reason {
                        self.worker_fsm.mark_sleeping(None, reason).await;
                    }
                    return None;
                }
                Some(resp)
            }
            Err(_) => {
                if let Some(reason) = mark_sleeping_reason {
                    self.worker_fsm.mark_sleeping(None, reason).await;
                }
                None
            }
        }
    }

    pub async fn cached_or_upstream(
        &self,
        key: &str,
        path: &str,
        query_string: &str,
        default: Value,
    ) -> Value {
        if let Some(up) = self
            .try_upstream_get(path, query_string, 5.0, Some("upstream_fetch_failed"))
            .await
        {
            if up.status == 200 {
                if let Ok(data) = up.json() {
                    let _ = self.store.set_meta(key, &data).await;
                    return data;
                }
            }
        }
        self.store.get_meta(key).await.unwrap_or(default)
    }

    pub async fn try_direct_forward(
        &self,
        method: &str,
        path: &str,
        query_string: &str,
        body: Option<&Value>,
        idempotency_key: &str,
        timeout_sec: f64,
    ) -> Option<Response> {
        if !self.is_online() {
            return None;
        }
        if self.store.count_pending_commands().await > 0 {
            return None;
        }
        let mut hdrs = HashMap::new();
        hdrs.insert("X-Idempotency-Key".to_string(), idempotency_key.to_string());
        let resp = match self
            .transport
            .request_json_body(method, path, query_string, Some(hdrs), body, timeout_sec)
            .await
        {
            Ok(r) => r,
            Err(_) => {
                self.worker_fsm
                    .mark_sleeping(None, "upstream_unreachable")
                    .await;
                return None;
            }
        };
        if (200..300).contains(&resp.status) {
            self.replicator.trigger_sync();
            return Some(Self::to_response(resp));
        }
        if (400..500).contains(&resp.status) {
            return Some(Self::to_response(resp));
        }
        if matches!(resp.status, 502 | 503 | 504) {
            self.worker_fsm
                .mark_sleeping(None, "upstream_unreachable")
                .await;
            return None;
        }
        Some(Self::to_response(resp))
    }

    #[allow(clippy::too_many_arguments)]
    pub async fn forward_or_stage(
        &self,
        method: &str,
        path: &str,
        query_string: &str,
        body: Option<&Value>,
        session_id: Option<&str>,
        staged_meta: Option<&Value>,
        idempotency_key: Option<String>,
        wake_reason: &str,
    ) -> Response {
        let idem = idempotency_key.unwrap_or_else(|| format!("gw_{}", Uuid::new_v4().simple()));
        if let Some(direct) = self
            .try_direct_forward(method, path, query_string, body, &idem, 20.0)
            .await
        {
            return direct;
        }
        match self
            .outbox
            .enqueue_and_stage(
                &idem,
                method,
                path,
                query_string,
                body,
                session_id,
                staged_meta,
                wake_reason,
            )
            .await
        {
            Ok(cmd) => Json(json!({
                "ok": true,
                "queued": true,
                "command_id": cmd.get("idempotency_key").cloned().unwrap_or_else(|| json!(idem)),
                "outbox_id": cmd.get("id").cloned().unwrap_or(Value::Null),
                "worker_state": self.worker_fsm.state(),
            }))
            .into_response(),
            Err(e) => json_error(StatusCode::INTERNAL_SERVER_ERROR, &e),
        }
    }

    pub async fn stage_session_write(
        &self,
        method: &str,
        path: &str,
        headers: &HeaderMap,
        body_bytes: Option<&[u8]>,
        session_id: Option<&str>,
    ) -> Response {
        let body = body_bytes.map(parse_json_object_or_empty);
        self.forward_or_stage(
            method,
            path,
            "",
            body.as_ref(),
            session_id,
            None,
            Self::header_idempotency_key(headers),
            "user_write",
        )
        .await
    }

    pub async fn proxy_live_or_wake(
        &self,
        method: &str,
        path: &str,
        query_string: &str,
        headers: &HeaderMap,
        body: Vec<u8>,
        wake_reason: &str,
    ) -> Response {
        if self.is_online() {
            if let Ok(resp) = self
                .transport
                .request_bytes(
                    method,
                    path,
                    query_string,
                    Some(Self::forwarded_request_headers(headers)),
                    body,
                    20.0,
                )
                .await
            {
                if !matches!(resp.status, 502 | 503 | 504) {
                    return Self::to_response(resp);
                }
            }
            self.worker_fsm
                .mark_sleeping(None, &format!("{wake_reason}_unreachable"))
                .await;
        }
        self.worker_fsm.ensure_waking(wake_reason);
        (
            StatusCode::SERVICE_UNAVAILABLE,
            Json(json!({
                "detail": "Desktop is waking up — retry shortly",
                "worker_state": self.worker_fsm.state(),
            })),
        )
            .into_response()
    }
}
