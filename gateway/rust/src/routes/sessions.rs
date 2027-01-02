use axum::body::{Body, Bytes};
use axum::extract::{DefaultBodyLimit, Path, Query, RawQuery, State};
use axum::http::header::{CACHE_CONTROL, CONTENT_SECURITY_POLICY, CONTENT_TYPE, LOCATION};
use axum::http::{HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Redirect, Response};
use axum::routing::{delete, get, post};
use axum::{Json, Router};
use serde::Deserialize;
use serde_json::{json, Value};
use uuid::Uuid;

use crate::presign::{
    hydrate_media_item, is_safe_inline_mime, is_safe_segment, presign_blob_get, presign_upload,
    sanitize_filename,
};
use crate::routes::context::{
    json_error, parse_json_object_or_empty, sanitize_power_payload, validate_path_id,
    GatewayContext,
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
        .route(
            "/api/v1/sessions/{session_id}/media/presign",
            post(presign_media_upload),
        )
        .route(
            "/api/v1/sessions/{session_id}/media/sign-urls",
            post(sign_media_urls),
        )
        .route(
            "/api/v1/sessions/{session_id}/media",
            get(list_session_media),
        )
        .route(
            "/api/v1/sessions/{session_id}/media/upload",
            post(upload_media_forward)
                .put(upload_media_forward)
                .layer(DefaultBodyLimit::disable()),
        )
        .route("/s/{session_id}/media/{media_id}", get(redirect_session_media))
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
                        if ctx.storage_configured() {
                            if let Some(entries) =
                                obj.get_mut("chat_entries").and_then(|v| v.as_array_mut())
                            {
                                for entry in entries.iter_mut() {
                                    *entry = ctx.hydrate_media_value(&session_id, entry);
                                }
                            }
                            if let Some(evts) =
                                obj.get_mut("events").and_then(|v| v.as_array_mut())
                            {
                                for ev in evts.iter_mut() {
                                    *ev = ctx.hydrate_media_value(&session_id, ev);
                                }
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
    let mut events = ctx.store.get_events_since(0, Some(&session_id), 1000).await;
    let versions = ctx.store.list_viz_versions(&session_id).await;
    chat_entries.extend(staged_entries);
    if ctx.storage_configured() {
        for entry in chat_entries.iter_mut() {
            *entry = ctx.hydrate_media_value(&session_id, entry);
        }
        for ev in events.iter_mut() {
            *ev = ctx.hydrate_media_value(&session_id, ev);
        }
    }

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
                builder = builder.header(CONTENT_SECURITY_POLICY, ctx.visualize_csp());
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
        builder = builder.header(CONTENT_SECURITY_POLICY, ctx.visualize_csp());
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
    let mut staged_meta = json!({
        "entry_type": "user_prompt",
        "text": prompt_str,
        "is_initial": true,
        "target": "@session",
    });
    if let Some(atts) = body.get("attachments").filter(|v| v.is_array()) {
        if let Some(m) = staged_meta.as_object_mut() {
            m.insert("attachments".to_string(), atts.clone());
        }
    }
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
    let mut staged_meta = json!({
        "entry_type": "user_prompt",
        "target": body.get("target").and_then(|v| v.as_str()).unwrap_or("@session"),
        "text": body.get("text").and_then(|v| v.as_str()).unwrap_or(""),
        "hard_interrupt": body.get("hard_interrupt").and_then(|v| v.as_bool()).unwrap_or(false),
    });
    if let Some(atts) = body.get("attachments").filter(|v| v.is_array()) {
        if let Some(m) = staged_meta.as_object_mut() {
            m.insert("attachments".to_string(), atts.clone());
        }
    }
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

async fn presign_media_upload(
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
    if !ctx.storage_configured() {
        return json_error(StatusCode::SERVICE_UNAVAILABLE, "Storage tier is not configured");
    }
    let body = parse_json_object_or_empty(&body_bytes);
    let filename = body
        .get("filename")
        .and_then(|v| v.as_str())
        .unwrap_or("file.bin");
    let size_bytes = body
        .get("size_bytes")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let explicit_id = body.get("media_id").and_then(|v| v.as_str());
    let force_chunked = body
        .get("force_chunked")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let max_bytes = ctx.cfg.storage_max_upload_mb.max(1).saturating_mul(1024 * 1024);

    match presign_upload(
        &ctx.cfg.storage_public_url,
        &ctx.cfg.storage_secret,
        &session_id,
        filename,
        size_bytes,
        max_bytes,
        ctx.cfg.storage_presign_ttl_sec,
        explicit_id,
        force_chunked,
    ) {
        Ok(res) => Json(res).into_response(),
        Err(msg) => json_error(StatusCode::BAD_REQUEST, &msg),
    }
}

async fn sign_media_urls(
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
    if !ctx.storage_configured() {
        return json_error(StatusCode::SERVICE_UNAVAILABLE, "Storage tier is not configured");
    }
    let body = parse_json_object_or_empty(&body_bytes);
    let signed: Vec<Value> = body
        .get("items")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter(|v| v.is_object())
                .map(|it| {
                    hydrate_media_item(
                        it,
                        &ctx.cfg.storage_public_url,
                        &ctx.cfg.storage_secret,
                        &session_id,
                        ctx.cfg.storage_presign_ttl_sec,
                    )
                })
                .collect()
        })
        .unwrap_or_default();
    Json(json!({ "session_id": session_id, "items": signed })).into_response()
}

async fn list_session_media(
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
        .try_upstream_get(&format!("/api/v1/sessions/{session_id}/media"), "", 5.0, None)
        .await
    {
        if up.status == 200 {
            if let Ok(mut data) = up.json() {
                if ctx.storage_configured() {
                    if let Some(items) = data.get_mut("items").and_then(|v| v.as_array_mut()) {
                        for it in items.iter_mut() {
                            *it = hydrate_media_item(
                                it,
                                &ctx.cfg.storage_public_url,
                                &ctx.cfg.storage_secret,
                                &session_id,
                                ctx.cfg.storage_presign_ttl_sec,
                            );
                        }
                    }
                }
                return Json(data).into_response();
            }
        }
    }
    let entries = ctx.store.get_recent_chat_entries(&session_id, 500).await;
    let mut seen: std::collections::BTreeMap<String, Value> = std::collections::BTreeMap::new();
    for ev in entries {
        let Some(raw) = ev.get("raw_payload").and_then(|v| v.as_object()) else {
            continue;
        };
        for key in ["attachments", "media"] {
            let Some(val) = raw.get(key) else { continue };
            let slice: Vec<&Value> = if let Some(arr) = val.as_array() {
                arr.iter().collect()
            } else if val.is_object() {
                vec![val]
            } else {
                Vec::new()
            };
            for it in slice {
                if let Some(mid) = it
                    .get("media_id")
                    .or_else(|| it.get("id"))
                    .and_then(|v| v.as_str())
                    .filter(|s| !s.is_empty())
                {
                    let hydrated = if ctx.storage_configured() {
                        hydrate_media_item(
                            it,
                            &ctx.cfg.storage_public_url,
                            &ctx.cfg.storage_secret,
                            &session_id,
                            ctx.cfg.storage_presign_ttl_sec,
                        )
                    } else {
                        it.clone()
                    };
                    seen.insert(mid.to_string(), hydrated);
                }
            }
        }
    }
    let items: Vec<Value> = seen.into_values().collect();
    Json(json!({ "session_id": session_id, "items": items })).into_response()
}

#[derive(Deserialize, Default)]
struct UploadForwardQuery {
    #[serde(default)]
    filename: String,
    #[serde(default)]
    media_id: Option<String>,
    #[serde(default)]
    mime_type: Option<String>,
}

/// Uniform UI -> Gateway -> Storage Tier streaming upload forwarder (O(1) RAM on Pi, zero Pi disk).
async fn upload_media_forward(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path(session_id): Path<String>,
    Query(q): Query<UploadForwardQuery>,
    body: Body,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if !ctx.storage_configured() {
        return json_error(StatusCode::SERVICE_UNAVAILABLE, "Storage tier is not configured");
    }

    let media_id = match q.media_id.as_deref().filter(|s| !s.is_empty()) {
        Some(m) if is_safe_segment(m) => m.to_string(),
        Some(_) => return json_error(StatusCode::BAD_REQUEST, "Invalid media_id"),
        None => format!("med_{}", &Uuid::new_v4().simple().to_string()[..12]),
    };
    let safe_name = sanitize_filename(if q.filename.is_empty() {
        "file.bin"
    } else {
        &q.filename
    });
    let ct_hint = q
        .mime_type
        .as_deref()
        .or_else(|| headers.get(CONTENT_TYPE).and_then(|v| v.to_str().ok()))
        .unwrap_or("application/octet-stream")
        .to_string();

    let admin_base = if !ctx.cfg.storage_lan_url.is_empty() {
        &ctx.cfg.storage_lan_url
    } else {
        &ctx.cfg.storage_public_url
    };
    let storage_url = format!(
        "{}/v1/admin/blobs/{session_id}/in/{media_id}",
        admin_base.trim_end_matches('/')
    );
    let req_body = reqwest::Body::wrap_stream(body.into_data_stream());
    let client = reqwest::Client::new();
    let resp = match client
        .put(&storage_url)
        .header("X-Storage-Token", &ctx.cfg.storage_secret)
        .body(req_body)
        .send()
        .await
    {
        Ok(r) => r,
        Err(e) => {
            return json_error(
                StatusCode::BAD_GATEWAY,
                &format!("Storage tier unreachable: {e}"),
            );
        }
    };

    let status = StatusCode::from_u16(resp.status().as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    let raw_bytes = resp.bytes().await.unwrap_or_default();
    if !status.is_success() {
        let msg = String::from_utf8_lossy(&raw_bytes);
        return json_error(status, &format!("Storage tier error: {msg}"));
    }
    let stored: Value = serde_json::from_slice(&raw_bytes).unwrap_or_else(|_| json!({}));
    let size_bytes = stored
        .get("size_bytes")
        .and_then(|v| v.as_u64())
        .unwrap_or(0);
    let sha256 = stored
        .get("sha256")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let signed_get = presign_blob_get(
        &ctx.cfg.storage_public_url,
        &ctx.cfg.storage_secret,
        &session_id,
        "in",
        &media_id,
        &ct_hint,
        if is_safe_inline_mime(&ct_hint) {
            "inline"
        } else {
            "attachment"
        },
        &safe_name,
        ctx.cfg.storage_presign_ttl_sec,
    );

    (
        StatusCode::CREATED,
        Json(json!({
            "media_id": media_id,
            "session_id": session_id,
            "bucket": "in",
            "filename": safe_name,
            "mime_type": ct_hint,
            "size_bytes": size_bytes,
            "sha256": sha256,
            "url": signed_get,
            "embed_url": format!("/s/{session_id}/media/{media_id}"),
        })),
    )
        .into_response()
}

#[derive(Deserialize, Default)]
struct MediaRedirectQuery {
    #[serde(default)]
    variant: String,
    #[serde(default)]
    download: bool,
    #[serde(default)]
    bucket: String,
    #[serde(default)]
    ct: String,
    #[serde(default, rename = "fn")]
    filename: String,
}

/// Stable non-expiring media route for Chat & Visualize HTML -> 307 redirect to freshly signed Storage URL.
async fn redirect_session_media(
    State(ctx): State<GatewayContext>,
    headers: HeaderMap,
    Path((session_id, media_id)): Path<(String, String)>,
    Query(q): Query<MediaRedirectQuery>,
) -> Response {
    if let Err(r) = ctx.verify_client(&headers) {
        return r;
    }
    if let Err(r) = validate_path_id(&session_id) {
        return r;
    }
    if !is_safe_segment(&media_id) {
        return json_error(StatusCode::BAD_REQUEST, "Invalid media_id");
    }
    if !ctx.storage_configured() {
        return json_error(StatusCode::SERVICE_UNAVAILABLE, "Storage tier is not configured");
    }

    // Look up metadata from mirrored chat entries (zero Desktop wake!)
    let mut found_bucket = String::new();
    let mut found_ct = String::new();
    let mut found_fn = String::new();
    let mut has_web_video = false;
    let entries = ctx.store.get_recent_chat_entries(&session_id, 500).await;
    'outer: for ev in entries.iter().rev() {
        let Some(raw) = ev.get("raw_payload").and_then(|v| v.as_object()) else {
            continue;
        };
        for key in ["media", "attachments"] {
            let Some(val) = raw.get(key) else { continue };
            let items: Vec<&Value> = if let Some(arr) = val.as_array() {
                arr.iter().collect()
            } else if val.is_object() {
                vec![val]
            } else {
                Vec::new()
            };
            for it in items {
                let id_match = it
                    .get("media_id")
                    .or_else(|| it.get("id"))
                    .and_then(|v| v.as_str())
                    == Some(media_id.as_str());
                if id_match {
                    let dir = it.get("direction").and_then(|v| v.as_str()).unwrap_or("");
                    found_bucket = it
                        .get("bucket")
                        .and_then(|v| v.as_str())
                        .unwrap_or(if dir == "output" { "out" } else { "in" })
                        .to_string();
                    found_ct = it
                        .get("mime_type")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    found_fn = it
                        .get("filename")
                        .and_then(|v| v.as_str())
                        .unwrap_or("")
                        .to_string();
                    has_web_video = it
                        .get("has_web_video")
                        .and_then(|v| v.as_bool())
                        .unwrap_or(false);
                    break 'outer;
                }
            }
        }
    }

    // If not yet in local mirror and Desktop is online, query Desktop media metadata once
    if found_ct.is_empty() && ctx.is_online() {
        if let Some(up) = ctx
            .try_upstream_get(&format!("/api/v1/sessions/{session_id}/media"), "", 3.0, None)
            .await
        {
            if up.status == 200 {
                if let Ok(data) = up.json() {
                    if let Some(arr) = data.get("items").and_then(|v| v.as_array()) {
                        for it in arr {
                            let id_match = it
                                .get("media_id")
                                .or_else(|| it.get("id"))
                                .and_then(|v| v.as_str())
                                == Some(media_id.as_str());
                            if id_match {
                                let dir = it.get("direction").and_then(|v| v.as_str()).unwrap_or("");
                                found_bucket = it
                                    .get("bucket")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or(if dir == "output" { "out" } else { "in" })
                                    .to_string();
                                found_ct = it
                                    .get("mime_type")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                found_fn = it
                                    .get("filename")
                                    .and_then(|v| v.as_str())
                                    .unwrap_or("")
                                    .to_string();
                                has_web_video = it
                                    .get("has_web_video")
                                    .and_then(|v| v.as_bool())
                                    .unwrap_or(false);
                                break;
                            }
                        }
                    }
                }
            }
        }
    }

    let variant = q.variant.trim().to_ascii_lowercase();
    let (target_bucket, target_id, target_ct, target_fn, target_disp) = match variant.as_str() {
        "thumb" => (
            "derived".to_string(),
            format!("{media_id}.thumb"),
            "image/webp".to_string(),
            format!("{media_id}.webp"),
            "inline",
        ),
        "poster" => (
            "derived".to_string(),
            format!("{media_id}.poster"),
            "image/webp".to_string(),
            format!("{media_id}.poster.webp"),
            "inline",
        ),
        "web" => (
            "derived".to_string(),
            format!("{media_id}.web"),
            "video/mp4".to_string(),
            if !found_fn.is_empty() {
                found_fn
            } else {
                format!("{media_id}.mp4")
            },
            if q.download { "attachment" } else { "inline" },
        ),
        _ => {
            if !q.download && has_web_video && found_ct.starts_with("video/") {
                (
                    "derived".to_string(),
                    format!("{media_id}.web"),
                    "video/mp4".to_string(),
                    if !found_fn.is_empty() {
                        found_fn
                    } else {
                        format!("{media_id}.mp4")
                    },
                    "inline",
                )
            } else {
                let b = if matches!(q.bucket.as_str(), "in" | "out" | "derived") {
                    q.bucket.clone()
                } else if !found_bucket.is_empty() {
                    found_bucket
                } else {
                    "out".to_string()
                };
                let ct = if !found_ct.is_empty() {
                    found_ct
                } else if !q.ct.is_empty() {
                    q.ct.clone()
                } else {
                    "application/octet-stream".to_string()
                };
                let fn_name = if !found_fn.is_empty() {
                    found_fn
                } else if !q.filename.is_empty() {
                    q.filename.clone()
                } else {
                    format!("{media_id}.bin")
                };
                let disp = if !q.download && is_safe_inline_mime(&ct) {
                    "inline"
                } else {
                    "attachment"
                };
                (b, media_id.clone(), ct, fn_name, disp)
            }
        }
    };

    let signed = presign_blob_get(
        &ctx.cfg.storage_public_url,
        &ctx.cfg.storage_secret,
        &session_id,
        &target_bucket,
        &target_id,
        &target_ct,
        target_disp,
        &target_fn,
        ctx.cfg.storage_presign_ttl_sec,
    );

    Response::builder()
        .status(StatusCode::TEMPORARY_REDIRECT)
        .header(LOCATION, signed)
        .header(CACHE_CONTROL, "no-store")
        .body(Body::empty())
        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response())
}
