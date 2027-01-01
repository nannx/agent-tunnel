use axum::body::{Body, Bytes};
use axum::extract::{Path, Query, RawQuery, State};
use axum::http::header::{CACHE_CONTROL, CONTENT_SECURITY_POLICY, CONTENT_TYPE};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Redirect, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;

use crate::routes::context::{
    json_error, parse_json_object_or_empty, sanitize_power_payload, validate_path_id,
    GatewayContext, VISUALIZE_CSP,
};
use crate::store::now_unix_f64;

pub fn build_sessions_router() -> Router<GatewayContext> {
    Router::new()
        .route("/api/v1/fleet", get(fleet))
        .route("/api/v1/sessions", post(create_session))
        .route(
            "/api/v1/sessions/{session_id}",
            get(session_detail).delete(delete_session),
        )
        .route("/api/v1/providers", get(providers))
        .route("/api/v1/repos", get(repos))
        .route("/api/v1/quotas", get(quotas))
        .route("/api/v1/sessions/{session_id}/raw", get(session_raw))
        .route("/api/v1/sessions/{session_id}/diffs", get(session_diffs))
        .route(
            "/api/v1/sessions/{session_id}/schedules",
            get(session_schedules).post(create_schedule),
        )
        .route(
            "/api/v1/sessions/{session_id}/schedules/{schedule_id}",
            delete(cancel_schedule),
        )
        .route(
            "/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now",
            post(run_schedule_now),
        )
        .route(
            "/api/v1/sessions/{session_id}/visualize",
            get(session_visualize),
        )
        .route(
            "/api/v1/sessions/{session_id}/visualize/refresh",
            post(refresh_visualize),
        )
        .route("/s/{session_id}/viz", get(viz_root))
        .route("/s/{session_id}/viz/", get(viz_index))
        .route("/s/{session_id}/viz/{*asset_path}", get(viz_asset_path))
        .route("/api/v1/sessions/{session_id}/steer", post(steer_session))
        .route("/api/v1/gates/{gate_id}/resolve", post(resolve_gate))
        .route("/api/v1/sessions/{session_id}/yolo", post(set_yolo))
        .route("/api/v1/sessions/{session_id}/archive", post(archive_session))
        .route("/api/v1/sessions/{session_id}/agents", post(add_agent))
        .route("/api/v1/sessions/{session_id}/land", post(land_session))
        .route("/api/v1/sessions/{session_id}/merge-slice", post(merge_slice))
}

fn staged_chat_entries(session_id: &str, pending: &[Value]) -> Vec<Value> {
    let mut out = Vec::new();
    for cmd in pending {
        let Some(meta_obj) = cmd.get("staged_meta").and_then(|v| v.as_object()) else {
            continue;
        };
        if !meta_obj.contains_key("text") {
            continue;
        }
        let delivery = cmd
            .get("status")
            .and_then(|v| v.as_str())
            .unwrap_or("QUEUED")
            .to_ascii_lowercase();
        let idem = cmd
            .get("idempotency_key")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let cmd_id = cmd.get("id").and_then(|v| v.as_i64()).unwrap_or(0);
        let created_at = cmd
            .get("created_at")
            .and_then(|v| v.as_f64())
            .unwrap_or_else(now_unix_f64);

        let mut raw_payload = meta_obj.clone();
        if !raw_payload.contains_key("entry_type") {
            raw_payload.insert("entry_type".to_string(), json!("user_prompt"));
        }
        raw_payload.insert("delivery_state".to_string(), json!(delivery));
        raw_payload.insert("command_id".to_string(), json!(idem));

        let mut entry = meta_obj.clone();
        entry.insert("seq_id".to_string(), json!(-cmd_id));
        entry.insert("kind".to_string(), json!("chat_entry"));
        entry.insert("session_id".to_string(), json!(session_id));
        entry.insert("agent_id".to_string(), json!("user"));
        entry.insert("raw_payload".to_string(), Value::Object(raw_payload));
        entry.insert("delivery_state".to_string(), json!(delivery));
        entry.insert("command_id".to_string(), json!(idem));
        entry.insert("created_at".to_string(), json!(created_at));
        entry.insert("optimistic".to_string(), json!(true));
        out.push(Value::Object(entry));
    }
    out
}

fn percent_encode_query_val(raw: &str) -> String {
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

async fn fleet(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    ctx.worker_fsm.on_app_open();
    if let Some(up) = ctx
        .try_upstream_get("/api/v1/fleet", "", 3.0, Some("fleet_fetch_failed"))
        .await
    {
        if up.status == 200 {
            if let Ok(mut data) = up.json() {
                if let Some(obj) = data.as_object_mut() {
                    if let Some(pwr) = obj.remove("power") {
                        obj.insert("power".to_string(), sanitize_power_payload(pwr));
                    }
                    if let Some(sessions) = obj.get("sessions").and_then(|v| v.as_array()) {
                        let _ = ctx.store.upsert_sessions_from_fleet(sessions).await;
                    }
                }
                if data.is_object() {
                    let _ = ctx.store.set_meta("fleet", &data).await;
                }
            }
        }
    }
    let meta = ctx.store.get_meta("fleet").await.unwrap_or_else(|| json!({}));
    let mut resp = match meta {
        Value::Object(m) => m,
        _ => serde_json::Map::new(),
    };
    if let Some(pwr) = resp.remove("power") {
        resp.insert("power".to_string(), sanitize_power_payload(pwr));
    }
    let meta_seq = resp
        .get("latest_seq")
        .and_then(|v| v.as_i64())
        .unwrap_or(0);
    resp.insert(
        "sessions".to_string(),
        json!(ctx.store.list_mirror_sessions().await),
    );
    resp.insert("gateway".to_string(), ctx.worker_fsm.snapshot());
    resp.insert(
        "latest_seq".to_string(),
        json!(meta_seq.max(ctx.store.latest_seq())),
    );
    resp.insert(
        "pending_commands".to_string(),
        json!(ctx.store.list_pending_commands(None).await),
    );
    Json(Value::Object(resp)).into_response()
}

async fn session_detail(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    let mirror = ctx.store.get_mirror_session(&session_id).await;
    let provisional = mirror
        .as_ref()
        .and_then(|m| m.get("provisional"))
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let pending = ctx.store.list_pending_commands(Some(&session_id)).await;
    let staged_entries = staged_chat_entries(&session_id, &pending);

    if !provisional {
        if let Some(up) = ctx
            .try_upstream_get(
                &format!("/api/v1/sessions/{session_id}"),
                "",
                5.0,
                Some("session_fetch_failed"),
            )
            .await
        {
            if up.status == 200 {
                if let Ok(mut data) = up.json() {
                    if let Some(obj) = data.as_object_mut() {
                        if let Some(viz) = obj.get("visualizations").and_then(|v| v.as_array()) {
                            if !viz.is_empty() {
                                let _ = ctx.store.save_viz_versions(&session_id, viz).await;
                            }
                        }
                        if !staged_entries.is_empty() {
                            if let Some(entries) =
                                obj.get_mut("chat_entries").and_then(|v| v.as_array_mut())
                            {
                                entries.extend(staged_entries.clone());
                            }
                        }
                        obj.insert("pending_commands".to_string(), json!(pending));
                        obj.insert("gateway".to_string(), ctx.worker_fsm.snapshot());
                    }
                    return Json(data).into_response();
                }
            }
        }
    }

    let mut chat_entries = ctx.store.get_recent_chat_entries(&session_id, 500).await;
    let events = ctx.store.get_events_since(0, Some(&session_id), 1000).await;
    let versions = ctx.store.list_viz_versions(&session_id).await;
    chat_entries.extend(staged_entries);

    if mirror.is_none() && chat_entries.is_empty() && events.is_empty() && pending.is_empty() {
        return json_error(StatusCode::NOT_FOUND, "Session not found");
    }

    let (pending_gates, schedules) = ctx.cached_session_collections(&session_id).await;
    let agents = mirror
        .as_ref()
        .and_then(|m| m.get("agents"))
        .cloned()
        .unwrap_or_else(|| json!([]));
    let session_obj = mirror.unwrap_or_else(|| json!({ "id": session_id }));
    Json(json!({
        "session": session_obj,
        "agents": agents,
        "pending_gates": pending_gates,
        "schedules": schedules,
        "blackboard": [],
        "leases": [],
        "chat_entries": chat_entries,
        "events": events,
        "visualizations": versions,
        "pending_commands": pending,
        "gateway": ctx.worker_fsm.snapshot(),
        "latest_seq": ctx.store.latest_seq(),
    }))
    .into_response()
}

async fn providers(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let data = ctx
        .cached_or_upstream("providers", "/api/v1/providers", "", json!({ "providers": [] }))
        .await;
    Json(data).into_response()
}

async fn repos(State(ctx): State<GatewayContext>, headers: HeaderMap) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let data = ctx
        .cached_or_upstream("repos", "/api/v1/repos", "", json!({ "repos": [] }))
        .await;
    Json(data).into_response()
}

async fn quotas(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    RawQuery(qs): RawQuery,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let data = ctx
        .cached_or_upstream(
            "quotas",
            "/api/v1/quotas",
            qs.as_deref().unwrap_or(""),
            json!({ "fetched_at": now_unix_f64(), "providers": [] }),
        )
        .await;
    Json(data).into_response()
}

#[derive(Deserialize)]
struct RawQueryParams {
    #[serde(default)]
    from_seq: i64,
    #[serde(default)]
    to_seq: Option<i64>,
}

async fn session_raw(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    Query(q): Query<RawQueryParams>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    let from_seq = q.from_seq.max(0);
    let qs = match q.to_seq {
        Some(to) => format!("from_seq={from_seq}&to_seq={to}"),
        None => format!("from_seq={from_seq}"),
    };
    if let Some(up) = ctx
        .try_upstream_get(&format!("/api/v1/sessions/{session_id}/raw"), &qs, 5.0, None)
        .await
    {
        if up.status == 200 {
            if let Ok(data) = up.json() {
                return Json(data).into_response();
            }
        }
    }
    Json(json!({
        "session_id": session_id,
        "events": ctx.store.get_raw_events_range(&session_id, from_seq, q.to_seq, 1000).await,
        "blackboard": [],
    }))
    .into_response()
}

async fn session_diffs(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if let Some(up) = ctx
        .try_upstream_get(&format!("/api/v1/sessions/{session_id}/diffs"), "", 5.0, None)
        .await
    {
        if up.status == 200 {
            if let Ok(data) = up.json() {
                return Json(data).into_response();
            }
        }
    }
    Json(json!({ "files": [] })).into_response()
}

#[derive(Deserialize)]
struct SchedulesQuery {
    #[serde(default)]
    include_inactive: bool,
}

async fn session_schedules(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    Query(q): Query<SchedulesQuery>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    let qs = if q.include_inactive {
        "include_inactive=true"
    } else {
        ""
    };
    if let Some(up) = ctx
        .try_upstream_get(
            &format!("/api/v1/sessions/{session_id}/schedules"),
            qs,
            5.0,
            None,
        )
        .await
    {
        if up.status == 200 {
            if let Ok(data) = up.json() {
                return Json(data).into_response();
            }
        }
    }
    let (_gates, schedules) = ctx.cached_session_collections(&session_id).await;
    Json(json!({ "session_id": session_id, "schedules": schedules })).into_response()
}

async fn session_visualize(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if let Some(up) = ctx
        .try_upstream_get(
            &format!("/api/v1/sessions/{session_id}/visualize"),
            "",
            5.0,
            None,
        )
        .await
    {
        if up.status == 200 {
            if let Ok(data) = up.json() {
                if let Some(versions) = data.get("versions").and_then(|v| v.as_array()) {
                    if !versions.is_empty() {
                        let _ = ctx.store.save_viz_versions(&session_id, versions).await;
                    }
                }
                return Json(data).into_response();
            }
        }
    }
    let versions = ctx.store.list_viz_versions(&session_id).await;
    let latest = versions.first().cloned().unwrap_or(Value::Null);
    Json(json!({
        "session_id": session_id,
        "viz_url": format!("/s/{session_id}/viz/"),
        "versions": versions,
        "latest": latest,
    }))
    .into_response()
}

async fn viz_root(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    Redirect::temporary(&format!("/s/{session_id}/viz/")).into_response()
}

#[derive(Deserialize)]
struct VizQuery {
    #[serde(default)]
    v: Option<i64>,
}

async fn viz_index(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    Query(q): Query<VizQuery>,
) -> Response {
    serve_viz_asset(ctx, headers, session_id, "index.html".to_string(), q.v).await
}

async fn viz_asset_path(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path((session_id, asset_path)): Path<(String, String)>,
    Query(q): Query<VizQuery>,
) -> Response {
    serve_viz_asset(ctx, headers, session_id, asset_path, q.v).await
}

async fn serve_viz_asset(
    ctx: GatewayContext,
    headers: HeaderMap,
    session_id: String,
    asset_path: String,
    v: Option<i64>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    let trimmed = asset_path.trim_matches('/');
    let rel = if trimmed.is_empty() {
        "index.html"
    } else {
        trimmed
    };
    if rel.contains('\0')
        || rel.starts_with('/')
        || rel.starts_with('\\')
        || rel.contains('?')
        || rel.contains('#')
        || rel
            .replace('\\', "/")
            .split('/')
            .any(|seg| seg.is_empty() || seg == "." || seg == "..")
    {
        return json_error(StatusCode::NOT_FOUND, "Visualization asset not found");
    }
    let qs = match v {
        Some(ver) => format!("v={ver}"),
        None => String::new(),
    };

    if let Some(up) = ctx
        .try_upstream_get(&format!("/s/{session_id}/viz/{rel}"), &qs, 5.0, None)
        .await
    {
        if up.status == 200 {
            let cache_ver = match v {
                Some(ver) => ver,
                None => {
                    let versions = ctx.store.list_viz_versions(&session_id).await;
                    versions
                        .first()
                        .and_then(|x| x.get("version"))
                        .and_then(|x| x.as_i64())
                        .unwrap_or(1)
                }
            };
            let _ = ctx
                .store
                .save_viz_asset(&session_id, cache_ver, rel, &up.body)
                .await;
            let content_type = up
                .headers
                .iter()
                .find(|(k, _)| k.eq_ignore_ascii_case("content-type"))
                .map(|(_, v)| v.as_str())
                .unwrap_or("text/html");
            let is_html = content_type.contains("text/html") || rel.ends_with(".html");
            let mut builder = Response::builder()
                .status(StatusCode::OK)
                .header(CACHE_CONTROL, "no-store")
                .header(
                    CONTENT_TYPE,
                    HeaderValue::from_str(content_type)
                        .unwrap_or_else(|_| HeaderValue::from_static("text/html")),
                );
            if is_html {
                builder = builder.header(CONTENT_SECURITY_POLICY, VISUALIZE_CSP);
            }
            return builder
                .body(Body::from(up.body))
                .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
        }
    }

    let Some((data, media_type)) = ctx.store.read_viz_asset(&session_id, rel, v).await else {
        return json_error(StatusCode::NOT_FOUND, "Visualization asset not found");
    };
    let is_html = media_type.contains("text/html") || rel.ends_with(".html");
    let mut builder = Response::builder()
        .status(StatusCode::OK)
        .header(CACHE_CONTROL, "no-store")
        .header(
            CONTENT_TYPE,
            HeaderValue::from_str(&media_type)
                .unwrap_or_else(|_| HeaderValue::from_static("application/octet-stream")),
        );
    if is_html {
        builder = builder.header(CONTENT_SECURITY_POLICY, VISUALIZE_CSP);
    }
    builder
        .body(Body::from(data))
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}

// ------------------------------------------------------------------
// Outbox stageable writes
// ------------------------------------------------------------------

async fn create_session(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    let mut body = parse_json_object_or_empty(&body_bytes);
    let idem = GatewayContext::header_idempotency_key(&headers)
        .unwrap_or_else(|| format!("gw_{}", Uuid::new_v4().simple()));
    if let Some(direct) = ctx
        .try_direct_forward("POST", "/api/v1/sessions", "", Some(&body), &idem, 20.0)
        .await
    {
        return direct;
    }
    let session_id = body
        .get("session_id")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .unwrap_or_else(|| format!("sess_{}", &Uuid::new_v4().simple().to_string()[..8]));
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if let Some(obj) = body.as_object_mut() {
        obj.insert("session_id".to_string(), json!(session_id));
    }
    let now = now_unix_f64();
    let prompt_str = body
        .get("prompt")
        .and_then(|v| v.as_str())
        .unwrap_or("");
    let title = body
        .get("title")
        .and_then(|v| v.as_str())
        .filter(|s| !s.is_empty())
        .map(|s| s.to_string())
        .unwrap_or_else(|| {
            let t: String = prompt_str.chars().take(140).collect();
            if t.is_empty() {
                "New Session".to_string()
            } else {
                t
            }
        });
    let provisional = json!({
        "id": session_id,
        "title": title,
        "mode": body.get("mode").and_then(|v| v.as_str()).unwrap_or("repo"),
        "preset": body.get("preset").and_then(|v| v.as_str()).unwrap_or("manual"),
        "yolo_mode": body.get("yolo_mode").and_then(|v| v.as_bool()).unwrap_or(false),
        "state": "QUEUED",
        "provisional": true,
        "agents": [],
        "worktree_path": "",
        "routing_mode": body.get("routing_mode").and_then(|v| v.as_str()).unwrap_or("hybrid"),
        "created_at": now,
        "updated_at": now,
    });
    let _ = ctx.store.upsert_provisional_session(&provisional).await;
    let staged_meta = json!({
        "entry_type": "user_prompt",
        "text": prompt_str,
        "is_initial": true,
        "target": "@session",
    });
    match ctx
        .outbox
        .enqueue_and_stage(
            &idem,
            "POST",
            "/api/v1/sessions",
            "",
            Some(&body),
            Some(&session_id),
            Some(&staged_meta),
            "outbox_enqueue",
        )
        .await
    {
        Ok(cmd) => Json(json!({
            "session": provisional,
            "agents": [],
            "latest_seq": ctx.store.latest_seq(),
            "queued": true,
            "command_id": cmd.get("idempotency_key").cloned().unwrap_or_else(|| json!(idem)),
        }))
        .into_response(),
        Err(e) => json_error(StatusCode::INTERNAL_SERVER_ERROR, &e),
    }
}

async fn steer_session(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    let body = parse_json_object_or_empty(&body_bytes);
    let staged_meta = json!({
        "entry_type": "user_prompt",
        "target": body.get("target").and_then(|v| v.as_str()).unwrap_or("@session"),
        "text": body.get("text").and_then(|v| v.as_str()).unwrap_or(""),
        "hard_interrupt": body.get("hard_interrupt").and_then(|v| v.as_bool()).unwrap_or(false),
    });
    ctx.forward_or_stage(
        "POST",
        &format!("/api/v1/sessions/{session_id}/steer"),
        "",
        Some(&body),
        Some(&session_id),
        Some(&staged_meta),
        GatewayContext::header_idempotency_key(&headers),
        "user_write",
    )
    .await
}

#[derive(Deserialize)]
struct GateResolveQuery {
    #[serde(default)]
    decision: Option<String>,
}

async fn resolve_gate(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(gate_id): Path<String>,
    Query(q): Query<GateResolveQuery>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&gate_id) {
        return r;
    }
    let mut body = parse_json_object_or_empty(&body_bytes);
    let qs = if let Some(dec) = q.decision.as_deref().filter(|s| !s.is_empty()) {
        if let Some(obj) = body.as_object_mut() {
            obj.insert("decision".to_string(), json!(dec));
        }
        format!("decision={}", percent_encode_query_val(dec))
    } else {
        String::new()
    };
    ctx.forward_or_stage(
        "POST",
        &format!("/api/v1/gates/{gate_id}/resolve"),
        &qs,
        Some(&body),
        None,
        None,
        GatewayContext::header_idempotency_key(&headers),
        "user_write",
    )
    .await
}

async fn set_yolo(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    ctx.stage_session_write(
        "POST",
        &format!("/api/v1/sessions/{session_id}/yolo"),
        &headers,
        Some(&body_bytes),
        Some(&session_id),
    )
    .await
}

async fn archive_session(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    ctx.stage_session_write(
        "POST",
        &format!("/api/v1/sessions/{session_id}/archive"),
        &headers,
        Some(&body_bytes),
        Some(&session_id),
    )
    .await
}

async fn delete_session(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    let mirror = ctx.store.get_mirror_session(&session_id).await;
    let is_prov = mirror
        .as_ref()
        .and_then(|m| m.get("provisional"))
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    if is_prov {
        let cancelled = ctx
            .store
            .cancel_pending_commands_for_session(&session_id)
            .await
            .unwrap_or(0);
        let _ = ctx.store.prune_session_artifacts(&session_id).await;
        ctx.store.broadcast(json!({
            "kind": "outbox_updated",
            "session_id": session_id,
            "status": "CANCELLED",
            "queued_commands": ctx.store.pending_command_count(),
        }));
        return Json(json!({
            "ok": true,
            "deleted": true,
            "cancelled_provisional": true,
            "cancelled_commands": cancelled,
        }))
        .into_response();
    }
    let resp = ctx
        .stage_session_write(
            "DELETE",
            &format!("/api/v1/sessions/{session_id}"),
            &headers,
            None,
            Some(&session_id),
        )
        .await;
    if resp.status().as_u16() < 300 {
        let _ = ctx.store.prune_session_artifacts(&session_id).await;
    }
    resp
}

async fn add_agent(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    ctx.stage_session_write(
        "POST",
        &format!("/api/v1/sessions/{session_id}/agents"),
        &headers,
        Some(&body_bytes),
        Some(&session_id),
    )
    .await
}

async fn create_schedule(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    ctx.stage_session_write(
        "POST",
        &format!("/api/v1/sessions/{session_id}/schedules"),
        &headers,
        Some(&body_bytes),
        Some(&session_id),
    )
    .await
}

async fn cancel_schedule(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path((session_id, schedule_id)): Path<(String, String)>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if let Err(r) = validate_path_id(&schedule_id) {
        return r;
    }
    ctx.stage_session_write(
        "DELETE",
        &format!("/api/v1/sessions/{session_id}/schedules/{schedule_id}"),
        &headers,
        None,
        Some(&session_id),
    )
    .await
}

async fn run_schedule_now(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path((session_id, schedule_id)): Path<(String, String)>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if let Err(r) = validate_path_id(&schedule_id) {
        return r;
    }
    ctx.stage_session_write(
        "POST",
        &format!("/api/v1/sessions/{session_id}/schedules/{schedule_id}/run-now"),
        &headers,
        Some(&body_bytes),
        Some(&session_id),
    )
    .await
}

async fn refresh_visualize(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    body_bytes: Bytes,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    ctx.stage_session_write(
        "POST",
        &format!("/api/v1/sessions/{session_id}/visualize/refresh"),
        &headers,
        Some(&body_bytes),
        Some(&session_id),
    )
    .await
}

async fn land_session(
    State(ctx): State<GatewayContext>,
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
        "POST",
        &format!("/api/v1/sessions/{session_id}/land"),
        qs.as_deref().unwrap_or(""),
        &headers,
        body_bytes.to_vec(),
        "land",
    )
    .await
}

async fn merge_slice(
    State(ctx): State<GatewayContext>,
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
        "POST",
        &format!("/api/v1/sessions/{session_id}/merge-slice"),
        qs.as_deref().unwrap_or(""),
        &headers,
        body_bytes.to_vec(),
        "merge_slice",
    )
    .await
}
