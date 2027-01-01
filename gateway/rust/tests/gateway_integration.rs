use std::collections::HashMap;
use std::fs;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::body::Body;
use axum::http::{Method, Request, StatusCode};
use base64::engine::general_purpose::STANDARD as B64;
use base64::Engine;
use futures_util::{SinkExt, StreamExt};
use serde_json::{json, Value};
use tempfile::TempDir;
use tokio::net::TcpListener;
use tokio_tungstenite::tungstenite::client::IntoClientRequest;
use tokio_tungstenite::tungstenite::Message as TungMsg;
use tower::ServiceExt;

use agent_tunnel_gateway::build_gateway_app;
use agent_tunnel_gateway::config::GatewayConfig;
use agent_tunnel_gateway::protocol::{
    GatewayToWorkerFrame, WorkerToGatewayFrame, EPHEMERAL_STREAM_KINDS, HEARTBEAT_INTERVAL_SEC,
    HEARTBEAT_TIMEOUT_SEC, MAX_MESSAGE_BYTES, TUNNEL_ENDPOINT,
};
use agent_tunnel_gateway::store::sanitize_single_segment;
use agent_tunnel_gateway::transport::MockUpstreamHandler;
use agent_tunnel_gateway::tunnel::UpstreamResponse;
use agent_tunnel_gateway::wol::build_magic_packet;

#[derive(Clone, Default)]
struct MockUpstreamState {
    online: Arc<AtomicBool>,
    requests: Arc<Mutex<Vec<(String, String, HashMap<String, String>, Vec<u8>)>>>,
}

fn make_mock_handler(state: MockUpstreamState) -> MockUpstreamHandler {
    Arc::new(move |method, path, query, headers, body| {
        let st = state.clone();
        Box::pin(async move {
            let full_url = if query.is_empty() {
                path.clone()
            } else {
                format!("{path}?{query}")
            };
            st.requests
                .lock()
                .unwrap()
                .push((method.clone(), full_url.clone(), headers, body.clone()));
            if !st.online.load(Ordering::Acquire) {
                return Ok(UpstreamResponse {
                    status: 503,
                    headers: HashMap::from([("content-type".into(), "application/json".into())]),
                    body: serde_json::to_vec(&json!({"status": "sleeping"})).unwrap(),
                });
            }
            let (status, ct, payload) = if path == "/api/v1/health" {
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({"status": "ok", "latest_seq": 1})).unwrap(),
                )
            } else if path == "/api/v1/fleet" {
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({
                        "latest_seq": 2,
                        "sessions": [{"id": "sess_up1", "title": "Up", "state": "ACTIVE"}],
                        "power": {"auto_sleep_enabled": true, "wake_service_token": "must-strip-in-sqlite"},
                        "providers": [],
                        "repos": []
                    }))
                    .unwrap(),
                )
            } else if path == "/api/v1/providers" {
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({"providers": [{"id": "agy"}]})).unwrap(),
                )
            } else if path == "/api/v1/repos" {
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({"repos": []})).unwrap(),
                )
            } else if path == "/api/v1/sessions" && method == "POST" {
                let req_json: Value = serde_json::from_slice(&body).unwrap_or_else(|_| json!({}));
                let sid = req_json
                    .get("session_id")
                    .and_then(|v| v.as_str())
                    .unwrap_or("sess_up123");
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({
                        "session": {"id": sid, "title": "Up"},
                        "agents": [],
                        "latest_seq": 3
                    }))
                    .unwrap(),
                )
            } else if path.ends_with("/steer") {
                let sid = path.split('/').nth(4).unwrap_or("");
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({"dispatched_to": ["agy"], "session_id": sid}))
                        .unwrap(),
                )
            } else if path.ends_with("/resolve") {
                let gid = path.split('/').nth(4).unwrap_or("");
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({"gate": {"id": gid, "status": "APPROVED"}}))
                        .unwrap(),
                )
            } else if path.ends_with("/visualize") {
                let sid = path.split('/').nth(4).unwrap_or("");
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({
                        "session_id": sid,
                        "versions": [{"version": 1, "title": "V1", "files": ["index.html"]}]
                    }))
                    .unwrap(),
                )
            } else if path.starts_with("/s/") && path.ends_with("/index.html") {
                (200, "text/html", b"<html>upstream viz</html>".to_vec())
            } else if path.starts_with("/preview/") {
                (200, "text/html", format!("<html>preview {path}</html>").into_bytes())
            } else {
                (
                    200,
                    "application/json",
                    serde_json::to_vec(&json!({"ok": true, "path": path})).unwrap(),
                )
            };
            Ok(UpstreamResponse {
                status,
                headers: HashMap::from([("content-type".into(), ct.into())]),
                body: payload,
            })
        })
    })
}

fn make_config(tmp: &TempDir) -> GatewayConfig {
    GatewayConfig {
        upstream_url: String::new(),
        gateway_token: Some("gw-secret".to_string()),
        desktop_macs: vec!["aa:bb:cc:dd:ee:ff".to_string()],
        broadcast_addrs: vec!["255.255.255.255".to_string()],
        allowed_logins: vec!["alice@example.com".to_string()],
        require_tailscale_header: true,
        wake_timeout_sec: 5.0,
        health_probe_interval_sec: 0.2,
        wol_retry_interval_sec: 0.5,
        wol_burst_repeats: 1,
        wol_burst_interval_sec: 0.05,
        state_dir: tmp.path().join("state"),
        ..GatewayConfig::default()
    }
}

async fn req_json(
    router: &axum::Router,
    method: Method,
    uri: &str,
    headers: &[(&str, &str)],
    body: Option<Value>,
) -> (StatusCode, Value) {
    let mut builder = Request::builder().method(method).uri(uri);
    for (k, v) in headers {
        builder = builder.header(*k, *v);
    }
    let req_body = match body {
        Some(v) => {
            builder = builder.header("content-type", "application/json");
            Body::from(serde_json::to_vec(&v).unwrap())
        }
        None => Body::empty(),
    };
    let resp = router
        .clone()
        .oneshot(builder.body(req_body).unwrap())
        .await
        .unwrap();
    let status = resp.status();
    let bytes = axum::body::to_bytes(resp.into_body(), 1024 * 1024)
        .await
        .unwrap();
    let val = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
    (status, val)
}

async fn req_raw(
    router: &axum::Router,
    method: Method,
    uri: &str,
    headers: &[(&str, &str)],
) -> (StatusCode, axum::http::HeaderMap, String) {
    let mut builder = Request::builder().method(method).uri(uri);
    for (k, v) in headers {
        builder = builder.header(*k, *v);
    }
    let resp = router
        .clone()
        .oneshot(builder.body(Body::empty()).unwrap())
        .await
        .unwrap();
    let status = resp.status();
    let hdrs = resp.headers().clone();
    let bytes = axum::body::to_bytes(resp.into_body(), 1024 * 1024)
        .await
        .unwrap();
    (status, hdrs, String::from_utf8_lossy(&bytes).into_owned())
}

#[test]
fn test_shared_protocol_schema_and_all_7_golden_fixtures() {
    let manifest_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let schema_path = manifest_dir.join("../../protocol/worker_tunnel.json");
    let raw = fs::read_to_string(&schema_path).expect("read protocol/worker_tunnel.json");
    let doc: Value = serde_json::from_str(&raw).expect("parse protocol/worker_tunnel.json");

    let constants = doc.get("constants").unwrap();
    assert_eq!(constants["endpoint"].as_str().unwrap(), TUNNEL_ENDPOINT);
    assert_eq!(
        constants["heartbeat_interval_sec"].as_f64().unwrap(),
        HEARTBEAT_INTERVAL_SEC
    );
    assert_eq!(
        constants["heartbeat_timeout_sec"].as_f64().unwrap(),
        HEARTBEAT_TIMEOUT_SEC
    );
    assert_eq!(
        constants["max_message_bytes"].as_u64().unwrap() as usize,
        MAX_MESSAGE_BYTES
    );
    let schema_ephemeral: Vec<&str> = constants["ephemeral_stream_kinds"]
        .as_array()
        .unwrap()
        .iter()
        .map(|v| v.as_str().unwrap())
        .collect();
    assert_eq!(schema_ephemeral, EPHEMERAL_STREAM_KINDS);

    // Round-trip ALL 7 golden fixtures across both directions
    let g2w_examples = doc["examples"]["gateway_to_worker"].as_array().unwrap();
    assert_eq!(g2w_examples.len(), 3);
    for ex in g2w_examples {
        let parsed: GatewayToWorkerFrame =
            serde_json::from_value(ex.clone()).expect("deserialize gateway_to_worker example");
        let re_encoded = serde_json::to_value(&parsed).unwrap();
        assert_eq!(&re_encoded, ex);
    }

    let w2g_examples = doc["examples"]["worker_to_gateway"].as_array().unwrap();
    assert_eq!(w2g_examples.len(), 4);
    for ex in w2g_examples {
        let parsed: WorkerToGatewayFrame =
            serde_json::from_value(ex.clone()).expect("deserialize worker_to_gateway example");
        let re_encoded = serde_json::to_value(&parsed).unwrap();
        assert_eq!(&re_encoded, ex);
    }

    // Strict segment sanitization rejects parent prefixes
    assert!(sanitize_single_segment("sess_abc123").is_ok());
    assert!(sanitize_single_segment("../sess_victim").is_err());
    assert!(sanitize_single_segment("a/b").is_err());
    assert!(sanitize_single_segment("..").is_err());
    assert!(sanitize_single_segment(".").is_err());

    // Verify WoL packet builder (102 bytes: 6x 0xFF + 16x MAC)
    let pkt = build_magic_packet("aa:bb:cc:dd:ee:ff").unwrap();
    assert_eq!(pkt.len(), 102);
    assert_eq!(&pkt[..6], &[0xff; 6]);
    assert_eq!(&pkt[6..12], &[0xaa, 0xbb, 0xcc, 0xdd, 0xee, 0xff]);
}

#[tokio::test]
async fn test_lazy_wake_health_viz_preview_traversal_and_runtime_config() {
    let tmp = TempDir::new().unwrap();
    let dist = tmp.path().join("dist");
    fs::create_dir_all(&dist).unwrap();
    fs::write(dist.join("index.html"), "<html>PWA SHELL</html>").unwrap();
    fs::write(
        dist.join("runtime-config.json"),
        serde_json::to_string(&json!({
            "server_url": "",
            "wake_url": "https://pi.ts.net/wake",
            "wake_token": "must-strip"
        }))
        .unwrap(),
    )
    .unwrap();

    let mut cfg = make_config(&tmp);
    cfg.client_dist_dir = Some(dist);
    cfg.allowed_origins = vec!["https://pi.tail.ts.net:8443".to_string()];

    let state = MockUpstreamState::default();
    let wol_count = Arc::new(AtomicUsize::new(0));
    let wol_c = Arc::clone(&wol_count);
    let app = build_gateway_app(
        cfg,
        Some(make_mock_handler(state.clone())),
        Some(Arc::new(move || {
            wol_c.fetch_add(1, Ordering::AcqRel);
            Ok(1)
        })),
    )
    .unwrap();

    let viz_base = app.ctx.store.viz_cache_dir.join("sess_viz1");
    fs::create_dir_all(viz_base.join("1")).unwrap();
    fs::write(viz_base.join("1").join("index.html"), "<html>cached viz</html>").unwrap();
    fs::write(viz_base.join("secret"), "SECRET").unwrap();

    let ts = [("Tailscale-User-Login", "alice@example.com")];
    let gw = [("X-Gateway-Token", "gw-secret")];

    let (st, health) = req_json(&app.router, Method::GET, "/api/v1/health", &[], None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(health["status"], "ok");
    assert_eq!(health["runtime"], "rust");

    let (st, fleet) = req_json(&app.router, Method::GET, "/api/v1/fleet", &ts, None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(fleet["sessions"], json!([]));

    let (st, _) = req_json(&app.router, Method::GET, "/api/v1/sessions/sess_unknown", &ts, None).await;
    assert_eq!(st, StatusCode::NOT_FOUND);

    // Offline viz serves with CSP and rejects traversal & path-id injection
    let (st, hdrs, body) = req_raw(&app.router, Method::GET, "/s/sess_viz1/viz/", &ts).await;
    assert_eq!(st, StatusCode::OK);
    assert!(body.contains("cached viz"));
    assert!(hdrs.contains_key("content-security-policy"));

    let (st, _, _) = req_raw(&app.router, Method::GET, "/s/sess_viz1/viz/..%2Fsecret", &ts).await;
    assert_eq!(st, StatusCode::NOT_FOUND);

    let (st, _, _) = req_raw(
        &app.router,
        Method::GET,
        "/s/..%2F..%2Fapi%2Fv1%2Fpower%2Fstatus/viz/index.html",
        &ts,
    )
    .await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    let (st, _, _) = req_raw(&app.router, Method::GET, "/api/v1/sessions/..%2Fhealth", &ts).await;
    assert_eq!(st, StatusCode::BAD_REQUEST);

    // Deep-link SPA route serves index.html with no-cache
    let (st, hdrs, body) = req_raw(&app.router, Method::GET, "/s/sess_abc123", &[]).await;
    assert_eq!(st, StatusCode::OK);
    assert!(body.contains("PWA SHELL"));
    assert_eq!(hdrs.get("cache-control").unwrap(), "no-cache");

    // runtime-config.json requires auth and strips wake_token
    let (st, _) = req_json(&app.router, Method::GET, "/runtime-config.json", &[], None).await;
    assert_eq!(st, StatusCode::UNAUTHORIZED);
    let (st, rc) = req_json(&app.router, Method::GET, "/runtime-config.json", &ts, None).await;
    assert_eq!(st, StatusCode::OK);
    assert!(rc["wake_token"].is_null());
    assert_eq!(rc["gateway_enabled"], true);

    assert_eq!(wol_count.load(Ordering::Acquire), 0);

    // P0-1: /preview/{session_id}/ (trailing slash!) must route to preview proxy, NOT 404
    state.online.store(true, Ordering::Release);
    let (st, _) = req_json(&app.router, Method::POST, "/internal/worker/hello", &gw, Some(json!({}))).await;
    assert_eq!(st, StatusCode::OK);

    let (st, _, body) = req_raw(&app.router, Method::GET, "/preview/sess_abc123/", &ts).await;
    assert_eq!(st, StatusCode::OK);
    assert!(body.contains("preview /preview/sess_abc123/"));

    // P1-5: sync_fleet_now sanitizes power.wake_service_token before persisting to SQLite
    app.ctx.replicator.sync_fleet_now().await;
    let stored_fleet = app.ctx.store.get_meta("fleet").await.unwrap();
    assert!(stored_fleet["power"]["wake_service_token"].is_null());

    app.shutdown();
}

#[tokio::test]
async fn test_staged_session_fifo_drain_and_offline_provisional_delete() {
    let tmp = TempDir::new().unwrap();
    let cfg = make_config(&tmp);
    let state = MockUpstreamState::default();
    let wol_count = Arc::new(AtomicUsize::new(0));
    let wol_c = Arc::clone(&wol_count);

    let app = build_gateway_app(
        cfg,
        Some(make_mock_handler(state.clone())),
        Some(Arc::new(move || {
            wol_c.fetch_add(1, Ordering::AcqRel);
            Ok(1)
        })),
    )
    .unwrap();

    let ts = [("Tailscale-User-Login", "alice@example.com")];
    let gw = [("X-Gateway-Token", "gw-secret")];

    let (st, created) = req_json(
        &app.router,
        Method::POST,
        "/api/v1/sessions",
        &ts,
        Some(json!({"prompt": "build rust gw", "mode": "scratch"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(created["queued"], true);
    let sid = created["session"]["id"].as_str().unwrap().to_string();
    assert!(sid.starts_with("sess_"));

    let (st, steered) = req_json(
        &app.router,
        Method::POST,
        &format!("/api/v1/sessions/{sid}/steer"),
        &ts,
        Some(json!({"target": "@agy", "text": "steer me"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(steered["queued"], true);

    let (st, gated) = req_json(
        &app.router,
        Method::POST,
        "/api/v1/gates/gate_42/resolve?decision=accept",
        &ts,
        Some(json!({})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(gated["queued"], true);

    let (st, detail) = req_json(
        &app.router,
        Method::GET,
        &format!("/api/v1/sessions/{sid}"),
        &ts,
        None,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    let entries = detail["chat_entries"].as_array().unwrap();
    assert!(entries
        .iter()
        .any(|e| e["raw_payload"]["text"] == "steer me"));

    state.online.store(true, Ordering::Release);
    let (st, hello) = req_json(
        &app.router,
        Method::POST,
        "/internal/worker/hello",
        &gw,
        Some(json!({"reason": "worker_hello"})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(hello["worker_state"], "online");

    for _ in 0..40 {
        let done = state
            .requests
            .lock()
            .unwrap()
            .iter()
            .any(|(_, u, _, _)| u.contains("/resolve"));
        if done {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }

    let urls: Vec<String> = state
        .requests
        .lock()
        .unwrap()
        .iter()
        .map(|(_, u, _, _)| u.clone())
        .collect();
    let idx_create = urls.iter().position(|u| u == "/api/v1/sessions").unwrap();
    let idx_steer = urls.iter().position(|u| u.ends_with("/steer")).unwrap();
    let idx_resolve = urls
        .iter()
        .position(|u| u.contains("/resolve?decision=accept"))
        .unwrap();
    assert!(idx_create < idx_steer && idx_steer < idx_resolve);

    state.online.store(false, Ordering::Release);
    let (st, _) = req_json(
        &app.router,
        Method::POST,
        "/internal/worker/sleeping",
        &gw,
        Some(json!({"next_wake_at": 1999999999.0})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);

    let (_, prov2) = req_json(
        &app.router,
        Method::POST,
        "/api/v1/sessions",
        &ts,
        Some(json!({"prompt": "cancel me", "mode": "scratch"})),
    )
    .await;
    let sid2 = prov2["session"]["id"].as_str().unwrap().to_string();
    let (st, del_res) = req_json(
        &app.router,
        Method::DELETE,
        &format!("/api/v1/sessions/{sid2}"),
        &ts,
        None,
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(del_res["cancelled_provisional"], true);
    assert_eq!(del_res["cancelled_commands"], 1);

    app.shutdown();
}

#[tokio::test]
async fn test_mirror_session_recency_order_and_power_token_stripping() {
    let tmp = TempDir::new().unwrap();
    let cfg = make_config(&tmp);
    let app = build_gateway_app(cfg, None, Some(Arc::new(|| Ok(1)))).unwrap();

    app.ctx
        .store
        .upsert_sessions_from_fleet(&[
            json!({"id": "sess_newest", "title": "Newest", "updated_at": 1700000900.0}),
            json!({"id": "sess_middle", "title": "Middle", "updated_at": 1700000500.0}),
            json!({"id": "sess_oldest", "title": "Oldest", "updated_at": 1700000100.0}),
        ])
        .await
        .unwrap();
    let ids: Vec<String> = app
        .ctx
        .store
        .list_mirror_sessions()
        .await
        .iter()
        .map(|s| s["id"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(ids, vec!["sess_newest", "sess_middle", "sess_oldest"]);

    app.ctx
        .store
        .set_meta(
            "fleet",
            &json!({
                "latest_seq": 10,
                "sessions": [],
                "power": {
                    "auto_sleep_enabled": true,
                    "wake_service_token": "secret-must-not-leak"
                }
            }),
        )
        .await
        .unwrap();

    let ts = [("Tailscale-User-Login", "alice@example.com")];
    let (st, pwr) = req_json(&app.router, Method::GET, "/api/v1/power/status", &ts, None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(pwr["cached"], true);
    assert!(pwr["wake_service_token"].is_null());

    app.shutdown();
}

#[tokio::test]
async fn test_worker_tunnel_rpc_and_heartbeat_watchdog() {
    let tmp = TempDir::new().unwrap();
    let mut cfg = make_config(&tmp);
    cfg.tunnel_heartbeat_timeout_sec = 0.35;

    let app = build_gateway_app(cfg, None, Some(Arc::new(|| Ok(1)))).unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let router = app.router.clone();
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, router).await;
    });

    let ws_url = format!("ws://{addr}{TUNNEL_ENDPOINT}");
    let mut req = ws_url.into_client_request().unwrap();
    req.headers_mut()
        .insert("X-Gateway-Token", "gw-secret".parse().unwrap());
    let (mut ws, _) = tokio_tungstenite::connect_async(req).await.unwrap();

    let hello_raw = ws.next().await.unwrap().unwrap().into_text().unwrap();
    let hello: Value = serde_json::from_str(&hello_raw).unwrap();
    assert_eq!(hello["type"], "gateway_hello");
    for _ in 0..20 {
        if app.ctx.worker_fsm.state() == "online" {
            break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert_eq!(app.ctx.worker_fsm.state(), "online");
    assert_eq!(app.ctx.transport.mode(), "worker_tunnel");

    let http_client = reqwest::Client::new();
    let rpc_url = format!("http://{addr}/api/v1/providers");
    let client_fut = tokio::spawn(async move {
        http_client
            .get(rpc_url)
            .header("Tailscale-User-Login", "alice@example.com")
            .send()
            .await
            .unwrap()
            .json::<Value>()
            .await
            .unwrap()
    });

    let mut answered_providers = false;
    for _ in 0..10 {
        let msg = tokio::time::timeout(Duration::from_secs(2), ws.next())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        if let TungMsg::Text(t) = msg {
            let v: Value = serde_json::from_str(&t).unwrap();
            if v["type"] == "http_request" {
                let req_id = v["req_id"].as_str().unwrap();
                let path = v["path"].as_str().unwrap();
                let body = if path == "/api/v1/providers" {
                    answered_providers = true;
                    json!({"providers": [{"id": "rust-tunnel-ok"}]})
                } else {
                    json!({"sessions": [], "providers": [], "repos": []})
                };
                let resp = json!({
                    "type": "http_response",
                    "req_id": req_id,
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body_b64": B64.encode(serde_json::to_vec(&body).unwrap()),
                });
                ws.send(TungMsg::Text(resp.to_string().into()))
                    .await
                    .unwrap();
                if answered_providers {
                    break;
                }
            }
        }
    }

    let providers_resp = client_fut.await.unwrap();
    assert_eq!(providers_resp["providers"][0]["id"], "rust-tunnel-ok");

    tokio::time::sleep(Duration::from_millis(550)).await;
    assert_eq!(app.ctx.worker_fsm.state(), "sleeping");
    assert_eq!(app.ctx.transport.mode(), "none");

    server.abort();
    app.shutdown();
}

#[tokio::test]
async fn test_client_ws_stream_replay_live_and_cursor_reset() {
    let tmp = TempDir::new().unwrap();
    let cfg = make_config(&tmp);
    let app = build_gateway_app(cfg, None, Some(Arc::new(|| Ok(1)))).unwrap();

    app.ctx
        .store
        .upsert_event(&json!({
            "seq_id": 5,
            "session_id": "sess_1",
            "kind": "chat_entry",
            "agent_id": "agy",
            "raw_payload": {"text": "hi from sqlite"}
        }))
        .await
        .unwrap();

    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let router = app.router.clone();
    let server = tokio::spawn(async move {
        let _ = axum::serve(listener, router).await;
    });

    // 1. Replay since=0 + live broadcast + live cursor_reset resets cursor to 0!
    let ws_url = format!("ws://{addr}/api/v1/stream?since=0");
    let mut req = ws_url.into_client_request().unwrap();
    req.headers_mut()
        .insert("Tailscale-User-Login", "alice@example.com".parse().unwrap());
    let (mut ws, _) = tokio_tungstenite::connect_async(req).await.unwrap();

    let f1: Value =
        serde_json::from_str(&ws.next().await.unwrap().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(f1["kind"], "worker_state");

    let f2: Value =
        serde_json::from_str(&ws.next().await.unwrap().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(f2["seq_id"], 5);
    assert_eq!(f2["raw_payload"]["text"], "hi from sqlite");

    app.ctx
        .store
        .broadcast(json!({"kind": "text_delta", "session_id": "sess_1", "delta": "hello"}));
    let f3: Value =
        serde_json::from_str(&ws.next().await.unwrap().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(f3["kind"], "text_delta");

    // Live cursor_reset must reset cursor so seq_id=1 (< 5) is delivered, NOT dropped!
    app.ctx.store.broadcast(json!({"kind": "cursor_reset", "latest_seq": 0}));
    let f4: Value =
        serde_json::from_str(&ws.next().await.unwrap().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(f4["kind"], "cursor_reset");

    app.ctx.store.broadcast(json!({
        "seq_id": 1,
        "session_id": "sess_1",
        "kind": "chat_entry",
        "raw_payload": {"text": "after reset"}
    }));
    let f5: Value =
        serde_json::from_str(&ws.next().await.unwrap().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(f5["seq_id"], 1);
    assert_eq!(f5["raw_payload"]["text"], "after reset");

    // 2. Stale cursor (> latest_seq) triggers cursor_reset + full replay
    let ws_url2 = format!("ws://{addr}/api/v1/stream?since=999");
    let mut req2 = ws_url2.into_client_request().unwrap();
    req2.headers_mut()
        .insert("Tailscale-User-Login", "alice@example.com".parse().unwrap());
    let (mut ws2, _) = tokio_tungstenite::connect_async(req2).await.unwrap();
    let _ws_state = ws2.next().await.unwrap().unwrap();
    let reset: Value =
        serde_json::from_str(&ws2.next().await.unwrap().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(reset["kind"], "cursor_reset");
    let replayed: Value =
        serde_json::from_str(&ws2.next().await.unwrap().unwrap().into_text().unwrap()).unwrap();
    assert_eq!(replayed["seq_id"], 5);

    server.abort();
    app.shutdown();
}

#[tokio::test]
async fn test_wake_compat_eager_toggle_and_outbox_422_cascade() {
    let tmp = TempDir::new().unwrap();
    let cfg = make_config(&tmp);
    let wol_count = Arc::new(AtomicUsize::new(0));
    let wol_c = Arc::clone(&wol_count);

    let online = Arc::new(AtomicBool::new(false));
    let online_h = Arc::clone(&online);
    let err_handler: MockUpstreamHandler = Arc::new(move |method, path, _q, _h, _b| {
        let is_on = online_h.load(Ordering::Acquire);
        Box::pin(async move {
            if !is_on {
                return Ok(UpstreamResponse {
                    status: 503,
                    headers: HashMap::from([("content-type".into(), "application/json".into())]),
                    body: serde_json::to_vec(&json!({"status": "sleeping"})).unwrap(),
                });
            }
            if method == "POST" && path == "/api/v1/sessions" {
                Ok(UpstreamResponse {
                    status: 422,
                    headers: HashMap::from([("content-type".into(), "application/json".into())]),
                    body: serde_json::to_vec(&json!({"detail": "invalid repo_path"})).unwrap(),
                })
            } else {
                Ok(UpstreamResponse {
                    status: 200,
                    headers: HashMap::from([("content-type".into(), "application/json".into())]),
                    body: serde_json::to_vec(&json!({"ok": true})).unwrap(),
                })
            }
        })
    });

    let app = build_gateway_app(
        cfg,
        Some(err_handler),
        Some(Arc::new(move || {
            wol_c.fetch_add(1, Ordering::AcqRel);
            Ok(1)
        })),
    )
    .unwrap();

    let ts = [("Tailscale-User-Login", "alice@example.com")];
    let bad_ts = [("Tailscale-User-Login", "mallory@evil.com")];

    let (st, _) = req_json(&app.router, Method::GET, "/wake/health", &bad_ts, None).await;
    assert_eq!(st, StatusCode::FORBIDDEN);
    let (st, wh) = req_json(&app.router, Method::GET, "/wake/health", &ts, None).await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(wh["service"], "agent-tunnel-gateway");

    let (st, sch) = req_json(
        &app.router,
        Method::POST,
        "/wake/schedule",
        &ts,
        Some(json!({"next_wake_at": 9999999999.0})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(sch["next_wake_at"], 9999999999.0);

    let (st, cfg_resp) = req_json(
        &app.router,
        Method::POST,
        "/api/v1/gateway/config",
        &ts,
        Some(json!({"wake_on_app_open": true})),
    )
    .await;
    assert_eq!(st, StatusCode::OK);
    assert_eq!(cfg_resp["wake_on_app_open"], true);

    let sid = "sess_fail422";
    app.ctx
        .store
        .upsert_provisional_session(&json!({"id": sid, "title": "Will fail", "provisional": true}))
        .await
        .unwrap();
    let c1 = app
        .ctx
        .outbox
        .enqueue_and_stage(
            "k-create-1",
            "POST",
            "/api/v1/sessions",
            "",
            Some(&json!({"session_id": sid, "prompt": "hi"})),
            Some(sid),
            None,
            "test",
        )
        .await
        .unwrap();
    let c1_dup = app
        .ctx
        .outbox
        .enqueue_and_stage(
            "k-create-1",
            "POST",
            "/api/v1/sessions",
            "",
            Some(&json!({"session_id": sid, "prompt": "hi"})),
            Some(sid),
            None,
            "test",
        )
        .await
        .unwrap();
    assert_eq!(c1["id"], c1_dup["id"]);
    app.ctx
        .outbox
        .enqueue_and_stage(
            "k-steer-1",
            "POST",
            &format!("/api/v1/sessions/{sid}/steer"),
            "",
            Some(&json!({"target": "@agy", "text": "follow"})),
            Some(sid),
            None,
            "test",
        )
        .await
        .unwrap();
    assert_eq!(app.ctx.store.pending_command_count(), 2);

    online.store(true, Ordering::Release);
    let claimed = app.ctx.store.claim_next_queued_command().await.unwrap();
    let outcome = app.ctx.outbox.deliver_one(&claimed).await;
    assert_eq!(outcome, "failed");
    assert_eq!(app.ctx.store.pending_command_count(), 0);
    assert!(app.ctx.store.get_mirror_session(sid).await.is_none());

    app.shutdown();
}
