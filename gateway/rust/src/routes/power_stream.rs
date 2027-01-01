use std::time::Duration;

use axum::body::Bytes;
use axum::extract::ws::{Message, WebSocket};
use axum::extract::{Path, Query, RawQuery, State, WebSocketUpgrade};
use axum::http::header::CACHE_CONTROL;
use axum::http::{HeaderMap, HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{any, get, post};
use axum::{Json, Router};
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::sync::broadcast::error::RecvError;

use crate::routes::context::{
    auth_error_response, sanitize_power_payload, validate_path_id, validate_preview_subpath,
    GatewayContext,
};

pub fn build_power_stream_router() -> Router<GatewayContext> {
    Router::new()
        .route("/api/v1/power/sleep", post(power_sleep))
        .route("/api/v1/power/keep-awake", post(power_keep_awake))
        .route("/api/v1/power/status", get(power_status))
        .route("/preview/{session_id}", any(preview_root))
        .route("/preview/{session_id}/", any(preview_root_slash))
        .route("/preview/{session_id}/{*subpath}", any(preview_subpath))
        .route("/api/v1/stream", get(ws_stream))
        .route("/runtime-config.json", get(runtime_config))
}

async fn power_sleep(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    RawQuery(qs): RawQuery,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if ctx.is_online() {
        match ctx
            .transport
            .request_bytes(
                "POST",
                "/api/v1/power/sleep",
                qs.as_deref().unwrap_or(""),
                Some(GatewayContext::forwarded_request_headers(&headers)),
                body_bytes.to_vec(),
                10.0,
            )
            .await
        {
            Ok(resp) => {
                if (200..300).contains(&resp.status) {
                    ctx.worker_fsm.mark_sleeping(None, "power_sleep").await;
                }
                return GatewayContext::to_response(resp);
            }
            Err(_) => {
                ctx.worker_fsm
                    .mark_sleeping(None, "power_sleep_unreachable")
                    .await;
            }
        }
    }
    Json(json!({ "ok": true, "already_sleeping": true })).into_response()
}

async fn power_keep_awake(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    RawQuery(qs): RawQuery,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    ctx.proxy_live_or_wake(
        "POST",
        "/api/v1/power/keep-awake",
        qs.as_deref().unwrap_or(""),
        &headers,
        body_bytes.to_vec(),
        "keep_awake",
    )
    .await
}

async fn power_status(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Some(up) = ctx
        .try_upstream_get(
            "/api/v1/power/status",
            "",
            5.0,
            Some("power_status_failed"),
        )
        .await
    {
        if up.status == 200 {
            if let Ok(data) = up.json() {
                if data.is_object() {
                    let cleaned = sanitize_power_payload(data);
                    let _ = ctx.store.set_meta("power_status", &cleaned).await;
                    let mut obj = match cleaned {
                        Value::Object(m) => m,
                        _ => serde_json::Map::new(),
                    };
                    obj.insert("gateway".to_string(), ctx.worker_fsm.snapshot());
                    obj.insert("worker_state".to_string(), json!(ctx.worker_fsm.state()));
                    obj.insert("cached".to_string(), json!(false));
                    return Json(Value::Object(obj)).into_response();
                }
            }
        }
    }
    let cached_power = match ctx.store.get_meta("power_status").await {
        Some(v) if v.is_object() => v,
        _ => match ctx.store.get_meta("fleet").await {
            Some(f) if f.get("power").map(|p| p.is_object()).unwrap_or(false) => {
                f.get("power").cloned().unwrap()
            }
            _ => json!({
                "auto_sleep_enabled": false,
                "sleep_inhibited": false,
                "can_auto_sleep_now": false,
                "blockers": [format!("worker_{}", ctx.worker_fsm.state())],
            }),
        },
    };
    let mut obj = match sanitize_power_payload(cached_power) {
        Value::Object(m) => m,
        _ => serde_json::Map::new(),
    };
    obj.insert("gateway".to_string(), ctx.worker_fsm.snapshot());
    obj.insert("worker_state".to_string(), json!(ctx.worker_fsm.state()));
    obj.insert("cached".to_string(), json!(true));
    Json(Value::Object(obj)).into_response()
}

async fn preview_root(
    State(ctx): State<GatewayContext>,
    method: Method,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    RawQuery(qs): RawQuery,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    ctx.proxy_live_or_wake(
        method.as_str(),
        &format!("/preview/{session_id}"),
        qs.as_deref().unwrap_or(""),
        &headers,
        body_bytes.to_vec(),
        "preview",
    )
    .await
}

async fn preview_root_slash(
    State(ctx): State<GatewayContext>,
    method: Method,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    RawQuery(qs): RawQuery,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    ctx.proxy_live_or_wake(
        method.as_str(),
        &format!("/preview/{session_id}/"),
        qs.as_deref().unwrap_or(""),
        &headers,
        body_bytes.to_vec(),
        "preview",
    )
    .await
}

async fn preview_subpath(
    State(ctx): State<GatewayContext>,
    method: Method,
    headers: HeaderMap,
    Path((session_id, subpath)): Path<(String, String)>,
    RawQuery(qs): RawQuery,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if let Err(r) = validate_preview_subpath(&subpath) {
        return r;
    }
    let path = if subpath.is_empty() {
        format!("/preview/{session_id}")
    } else {
        format!("/preview/{session_id}/{subpath}")
    };
    ctx.proxy_live_or_wake(
        method.as_str(),
        &path,
        qs.as_deref().unwrap_or(""),
        &headers,
        body_bytes.to_vec(),
        "preview",
    )
    .await
}

#[derive(Deserialize)]
struct StreamQuery {
    #[serde(default)]
    since: i64,
    #[serde(default)]
    session_id: Option<String>,
}

async fn ws_stream(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Query(q): Query<StreamQuery>,
    ws: WebSocketUpgrade,
) -> Response {
    if let Err(err) = ctx.auth.check_client_headers(&headers) {
        return auth_error_response(err);
    }
    let since = q.since.max(0);
    let session_id = q.session_id.filter(|s| !s.is_empty());
    ws.max_message_size(64 * 1024)
        .on_upgrade(move |socket| handle_client_stream(socket, ctx, since, session_id))
}

async fn send_ws_json(
    tx: &mut futures_util::stream::SplitSink<WebSocket, Message>,
    val: &Value,
) -> bool {
    match serde_json::to_string(val) {
        Ok(s) => tokio::time::timeout(
            Duration::from_secs(15),
            tx.send(Message::Text(s.into())),
        )
        .await
        .map(|r| r.is_ok())
        .unwrap_or(false),
        Err(_) => true,
    }
}

fn worker_state_frame(ctx: &GatewayContext) -> Value {
    let mut obj = match ctx.worker_fsm.snapshot() {
        Value::Object(m) => m,
        _ => serde_json::Map::new(),
    };
    obj.insert("kind".to_string(), json!("worker_state"));
    Value::Object(obj)
}

async fn handle_client_stream(
    socket: WebSocket,
    ctx: GatewayContext,
    since: i64,
    session_id: Option<String>,
) {
    // Subscribe BEFORE replay so events arriving during catch-up are never missed.
    let mut rx = ctx.store.subscribe_client();
    let (mut ws_tx, mut ws_rx) = socket.split();

    if !send_ws_json(&mut ws_tx, &worker_state_frame(&ctx)).await {
        return;
    }

    let mut cursor = since;
    let latest = ctx.store.latest_seq();
    if cursor > latest {
        cursor = 0;
        if !send_ws_json(&mut ws_tx, &json!({ "kind": "cursor_reset", "latest_seq": latest })).await
        {
            return;
        }
    }

    let replay = ctx
        .store
        .get_events_since(cursor, session_id.as_deref(), 1000)
        .await;
    for ev in replay {
        let ev_seq = ev.get("seq_id").and_then(|v| v.as_i64()).unwrap_or(0);
        if ev_seq > cursor {
            if !send_ws_json(&mut ws_tx, &ev).await {
                return;
            }
            cursor = ev_seq;
        }
    }

    let mut heartbeat = tokio::time::interval(Duration::from_secs(20));
    heartbeat.reset();

    loop {
        tokio::select! {
            recv = rx.recv() => {
                match recv {
                    Ok(frame) => {
                        let kind = frame.get("kind").and_then(|v| v.as_str()).unwrap_or("");
                        if kind == "cursor_reset" {
                            cursor = 0;
                        }
                        if let Some(seq) = frame.get("seq_id").and_then(|v| v.as_i64()) {
                            if seq <= cursor {
                                continue;
                            }
                            cursor = seq;
                        }
                        if let Some(ref filter_sid) = session_id {
                            if kind != "worker_state" && kind != "cursor_reset" {
                                if let Some(fsid) = frame.get("session_id").and_then(|v| v.as_str()) {
                                    if !fsid.is_empty() && fsid != filter_sid {
                                        continue;
                                    }
                                }
                            }
                        }
                        if !send_ws_json(&mut ws_tx, &frame).await {
                            return;
                        }
                        heartbeat.reset();
                    }
                    Err(RecvError::Lagged(_)) => {
                        // Re-emit latest non-persisted worker_state snapshot + catch up missed SQLite events
                        if !send_ws_json(&mut ws_tx, &worker_state_frame(&ctx)).await {
                            return;
                        }
                        let catchup = ctx.store.get_events_since(cursor, session_id.as_deref(), 1000).await;
                        for ev in catchup {
                            let ev_seq = ev.get("seq_id").and_then(|v| v.as_i64()).unwrap_or(0);
                            if ev_seq > cursor {
                                if !send_ws_json(&mut ws_tx, &ev).await {
                                    return;
                                }
                                cursor = ev_seq;
                            }
                        }
                    }
                    Err(RecvError::Closed) => return,
                }
            }
            _ = heartbeat.tick() => {
                if !send_ws_json(&mut ws_tx, &json!({ "kind": "heartbeat", "latest_seq": cursor })).await {
                    return;
                }
            }
            incoming = ws_rx.next() => {
                match incoming {
                    Some(Ok(Message::Ping(p))) => {
                        if tokio::time::timeout(Duration::from_secs(15), ws_tx.send(Message::Pong(p))).await.map(|r| r.is_err()).unwrap_or(true) {
                            return;
                        }
                    }
                    Some(Ok(Message::Close(_))) | Some(Err(_)) | None => return,
                    _ => {}
                }
            }
        }
    }
}

async fn runtime_config(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let mut data = serde_json::Map::new();
    if let Some(ref dist_dir) = ctx.cfg.client_dist_dir {
        let cfg_file = dist_dir.join("runtime-config.json");
        if let Ok(raw) = tokio::fs::read_to_string(&cfg_file).await {
            if let Ok(Value::Object(parsed)) = serde_json::from_str::<Value>(&raw) {
                data = parsed;
            }
        }
    }
    data.insert("wake_token".to_string(), Value::Null);
    data.entry("server_url".to_string())
        .or_insert_with(|| json!(""));
    data.entry("gateway_enabled".to_string())
        .or_insert_with(|| json!(true));
    data.entry("wake_on_app_open".to_string())
        .or_insert_with(|| json!(ctx.worker_fsm.wake_on_app_open()));

    let mut resp = (StatusCode::OK, Json(Value::Object(data))).into_response();
    resp.headers_mut()
        .insert(CACHE_CONTROL, HeaderValue::from_static("no-store"));
    resp
}
