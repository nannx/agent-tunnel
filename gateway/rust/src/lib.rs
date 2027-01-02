pub mod auth;
pub mod config;
pub mod outbox;
pub mod presign;
pub mod protocol;
pub mod replicator;
pub mod routes;
pub mod store;
pub mod transport;
pub mod tunnel;
pub mod wol;
pub mod worker_fsm;

use std::path::PathBuf;
use std::sync::Arc;

use axum::body::Body;
use axum::extract::{Path, State};
use axum::http::header::{CACHE_CONTROL, CONTENT_TYPE};
use axum::http::{HeaderValue, Method, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use axum::{Json, Router};
use serde_json::json;
use tokio::sync::Notify;
use tower_http::cors::{AllowHeaders, AllowOrigin, CorsLayer};

use crate::auth::GatewayAuth;
use crate::config::GatewayConfig;
use crate::outbox::OutboxDrainer;
use crate::replicator::UpstreamReplicator;
use crate::routes::context::{json_error, GatewayContext};
use crate::routes::power_stream::build_power_stream_router;
use crate::routes::sessions::build_sessions_router;
use crate::routes::worker::build_worker_router;
use crate::store::GatewayStore;
use crate::transport::{MockUpstreamHandler, UpstreamTransport};
use crate::tunnel::WorkerTunnel;
use crate::worker_fsm::{WolSender, WorkerLifecycleManager};

pub struct GatewayApp {
    pub router: Router,
    pub ctx: GatewayContext,
}

impl GatewayApp {
    pub fn shutdown(&self) {
        self.ctx.outbox.shutdown();
        self.ctx.replicator.shutdown();
        self.ctx.worker_fsm.shutdown();
    }
}

pub fn build_gateway_app(
    config: GatewayConfig,
    mock_upstream: Option<MockUpstreamHandler>,
    wol_sender: Option<WolSender>,
) -> Result<GatewayApp, String> {
    let cfg = config.normalize();
    let store = GatewayStore::open(&cfg)?;
    let auth = GatewayAuth::new(cfg.clone());
    let worker_tunnel = WorkerTunnel::new(cfg.tunnel_heartbeat_timeout_sec);
    let transport = UpstreamTransport::new(cfg.clone(), Arc::clone(&worker_tunnel), mock_upstream);

    let fleet_sync_notify = Arc::new(Notify::new());
    let outbox_notify = Arc::new(Notify::new());

    let worker_fsm = WorkerLifecycleManager::new(
        cfg.clone(),
        Arc::clone(&store),
        Arc::clone(&transport),
        wol_sender,
        Arc::clone(&fleet_sync_notify),
        Arc::clone(&outbox_notify),
    );
    let replicator = UpstreamReplicator::new(
        cfg.clone(),
        Arc::clone(&store),
        Arc::clone(&worker_fsm),
        Arc::clone(&transport),
        Arc::clone(&fleet_sync_notify),
    );
    let outbox = OutboxDrainer::new(
        Arc::clone(&store),
        Arc::clone(&worker_fsm),
        Arc::clone(&transport),
        Arc::clone(&outbox_notify),
        Arc::clone(&fleet_sync_notify),
    );

    worker_fsm.start();
    replicator.start();
    outbox.start();

    let ctx = GatewayContext {
        cfg: cfg.clone(),
        store,
        auth,
        worker_tunnel,
        transport,
        worker_fsm,
        replicator,
        outbox,
    };

    let mut router = Router::new()
        .merge(build_worker_router())
        .merge(build_sessions_router())
        .merge(build_power_stream_router());

    if let Some(ref dist_dir) = cfg.client_dist_dir {
        if dist_dir.is_dir() {
            router = router
                .route("/", get(serve_spa_root))
                .route("/{*full_path}", get(serve_spa_path));
        }
    }

    let mut app_router = router.with_state(ctx.clone());

    if !cfg.allowed_origins.is_empty() {
        let origins: Vec<HeaderValue> = cfg
            .allowed_origins
            .iter()
            .filter_map(|o| HeaderValue::from_str(o).ok())
            .collect();
        if !origins.is_empty() {
            let cors = CorsLayer::new()
                .allow_origin(AllowOrigin::list(origins))
                .allow_credentials(true)
                .allow_methods([
                    Method::GET,
                    Method::POST,
                    Method::PUT,
                    Method::DELETE,
                    Method::OPTIONS,
                ])
                .allow_headers(AllowHeaders::mirror_request());
            app_router = app_router.layer(cors);
        }
    }

    Ok(GatewayApp {
        router: app_router,
        ctx,
    })
}

async fn serve_spa_root(State(ctx): State<GatewayContext>) -> Response {
    serve_client_file(&ctx, "").await
}

async fn serve_spa_path(
    State(ctx): State<GatewayContext>,
    Path(full_path): Path<String>,
) -> Response {
    serve_client_file(&ctx, &full_path).await
}

async fn serve_client_file(ctx: &GatewayContext, full_path: &str) -> Response {
    let trimmed = full_path.trim_start_matches('/');
    if trimmed.starts_with("api/")
        || trimmed == "wake"
        || trimmed.starts_with("wake/")
        || trimmed.starts_with("internal/")
        || trimmed.starts_with("preview/")
        || trimmed == "ntfy"
        || trimmed.starts_with("ntfy/")
    {
        return json_error(StatusCode::NOT_FOUND, "Not found");
    }

    let Some(ref dist_dir) = ctx.cfg.client_dist_dir else {
        return Json(json!({ "status": "agent-tunnel gateway running (client not bundled locally)" }))
            .into_response();
    };
    let Ok(dist_canon) = tokio::fs::canonicalize(dist_dir).await else {
        return Json(json!({ "status": "agent-tunnel gateway running (client not bundled locally)" }))
            .into_response();
    };

    if !trimmed.is_empty() {
        let candidate_raw = PathBuf::from(&dist_canon).join(trimmed);
        if candidate_raw.file_name().and_then(|s| s.to_str()) == Some("runtime-config.json") {
            return json_error(StatusCode::UNAUTHORIZED, "Authentication required");
        }
        if let Ok(cand_canon) = tokio::fs::canonicalize(&candidate_raw).await {
            let is_file = tokio::fs::metadata(&cand_canon)
                .await
                .map(|m| m.is_file())
                .unwrap_or(false);
            if cand_canon.starts_with(&dist_canon) && is_file {
                let name = cand_canon.file_name().and_then(|s| s.to_str()).unwrap_or("");
                if name == "runtime-config.json" {
                    return json_error(StatusCode::UNAUTHORIZED, "Authentication required");
                }
                if let Ok(bytes) = tokio::fs::read(&cand_canon).await {
                    let mime = mime_guess::from_path(&cand_canon)
                        .first_or_octet_stream()
                        .essence_str()
                        .to_string();
                    let mut builder = Response::builder().status(StatusCode::OK).header(
                        CONTENT_TYPE,
                        HeaderValue::from_str(&mime)
                            .unwrap_or_else(|_| HeaderValue::from_static("application/octet-stream")),
                    );
                    let assets_dir = dist_canon.join("assets");
                    if matches!(name, "sw.js" | "index.html" | "manifest.webmanifest") {
                        builder = builder.header(CACHE_CONTROL, "no-cache");
                    } else if cand_canon.starts_with(&assets_dir) {
                        builder =
                            builder.header(CACHE_CONTROL, "public, max-age=31536000, immutable");
                    }
                    return builder
                        .body(Body::from(bytes))
                        .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
                }
            }
        }
    }

    let index_path = dist_canon.join("index.html");
    if let Ok(bytes) = tokio::fs::read(&index_path).await {
        return Response::builder()
            .status(StatusCode::OK)
            .header(CONTENT_TYPE, "text/html; charset=utf-8")
            .header(CACHE_CONTROL, "no-cache")
            .body(Body::from(bytes))
            .unwrap_or_else(|_| StatusCode::INTERNAL_SERVER_ERROR.into_response());
    }

    Json(json!({ "status": "agent-tunnel gateway running (client not bundled locally)" }))
        .into_response()
}
