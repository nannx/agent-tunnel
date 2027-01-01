use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::{State, WebSocketUpgrade};
use axum::http::HeaderMap;
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use serde_json::{json, Value};

use crate::protocol::{MAX_MESSAGE_BYTES, TUNNEL_ENDPOINT};
use crate::routes::context::{auth_error_response, parse_json_object_or_empty, GatewayContext};

pub fn build_worker_router() -> Router<GatewayContext> {
    Router::new()
        .route("/internal/worker/hello", post(worker_hello))
        .route("/internal/worker/sleeping", post(worker_sleeping))
        .route(TUNNEL_ENDPOINT, get(worker_link_ws))
        .route("/wake", get(wake_health).post(wake_post))
        .route("/wake/health", get(wake_health))
        .route("/wake/schedule", post(wake_schedule))
        .route("/api/v1/health", get(gateway_health))
        .route("/api/v1/gateway/status", get(gateway_status))
        .route("/api/v1/gateway/wake", post(gateway_wake))
        .route("/api/v1/gateway/config", post(gateway_config))
}

async fn worker_hello(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_worker(&headers) {
        return r;
    }
    let data = parse_json_object_or_empty(&body);
    let reason = data
        .get("reason")
        .and_then(|v| v.as_str())
        .unwrap_or("worker_hello");
    ctx.worker_fsm.mark_online(reason).await;
    Json(json!({ "ok": true, "worker_state": ctx.worker_fsm.state() })).into_response()
}

async fn worker_sleeping(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_worker(&headers) {
        return r;
    }
    let data = parse_json_object_or_empty(&body);
    let nxt = data.get("next_wake_at").and_then(|v| v.as_f64());
    ctx.worker_fsm.mark_sleeping(nxt, "worker_sleeping").await;
    Json(json!({ "ok": true, "worker_state": ctx.worker_fsm.state() })).into_response()
}

async fn worker_link_ws(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    ws: WebSocketUpgrade,
) -> Response {
    if let Err(err) = ctx.auth.check_worker_headers(&headers) {
        return auth_error_response(err);
    }
    ws.max_message_size(MAX_MESSAGE_BYTES)
        .on_upgrade(move |socket| async move {
            let since_seq = ctx.store.latest_seq();
            let tunnel = Arc::clone(&ctx.worker_tunnel);
            let fsm_conn = Arc::clone(&ctx.worker_fsm);
            let rep_frame = Arc::clone(&ctx.replicator);
            let fsm_sleep = Arc::clone(&ctx.worker_fsm);
            let fsm_disc = Arc::clone(&ctx.worker_fsm);

            tunnel
                .handle_connection(
                    socket,
                    since_seq,
                    move || async move {
                        // mark_online automatically notifies fleet_sync_notify & outbox_notify
                        fsm_conn.mark_online("worker_link").await;
                    },
                    move |frame| {
                        let rep = Arc::clone(&rep_frame);
                        async move {
                            rep.handle_frame(frame).await;
                        }
                    },
                    move |nxt| {
                        let fsm = Arc::clone(&fsm_sleep);
                        async move {
                            fsm.mark_sleeping(nxt, "worker_link_sleeping").await;
                        }
                    },
                    move || async move {
                        if fsm_disc.is_online() {
                            fsm_disc.mark_sleeping(None, "worker_link_closed").await;
                        }
                    },
                )
                .await;
        })
}

async fn wake_health(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let mut obj = match ctx.worker_fsm.snapshot() {
        Value::Object(m) => m,
        _ => serde_json::Map::new(),
    };
    obj.insert("ok".to_string(), json!(true));
    obj.insert("service".to_string(), json!("agent-tunnel-gateway"));
    obj.insert("desktop_macs".to_string(), json!(ctx.cfg.desktop_macs));
    obj.insert("broadcast_addrs".to_string(), json!(ctx.cfg.broadcast_addrs));
    Json(Value::Object(obj)).into_response()
}

async fn wake_post(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let data = parse_json_object_or_empty(&body);
    let reason = data
        .get("reason")
        .and_then(|v| v.as_str())
        .unwrap_or("wake_endpoint");
    Json(ctx.worker_fsm.ensure_waking(reason)).into_response()
}

async fn wake_schedule(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let data = parse_json_object_or_empty(&body);
    let nxt = data.get("next_wake_at").and_then(|v| v.as_f64());
    Json(ctx.worker_fsm.set_next_wake_at(nxt).await).into_response()
}

async fn gateway_health(State(ctx): State<GatewayContext>) -> Json<Value> {
    Json(json!({
        "status": "ok",
        "gateway": ctx.worker_fsm.snapshot(),
        "latest_seq": ctx.store.latest_seq(),
        "runtime": "rust",
    }))
}

async fn gateway_status(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let mut obj = match ctx.worker_fsm.snapshot() {
        Value::Object(m) => m,
        _ => serde_json::Map::new(),
    };
    obj.insert("transport_mode".to_string(), json!(ctx.transport.mode()));
    obj.insert("runtime".to_string(), json!("rust"));
    obj.insert(
        "pending_commands".to_string(),
        json!(ctx.store.list_pending_commands(None).await),
    );
    Json(Value::Object(obj)).into_response()
}

async fn gateway_wake(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    Json(ctx.worker_fsm.ensure_waking("manual_button")).into_response()
}

async fn gateway_config(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    body: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let data = parse_json_object_or_empty(&body);
    let wake_open = data
        .get("wake_on_app_open")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    ctx.worker_fsm.set_wake_on_app_open(wake_open).await;
    let snap = ctx.worker_fsm.snapshot();
    let mut bcast = match snap.clone() {
        Value::Object(m) => m,
        _ => serde_json::Map::new(),
    };
    bcast.insert("kind".to_string(), json!("worker_state"));
    ctx.store.broadcast(Value::Object(bcast));
    Json(snap).into_response()
}
