pub mod auth;
pub mod config;
pub mod range;
pub mod routes;
pub mod store;

use std::sync::Arc;

use axum::extract::DefaultBodyLimit;
use axum::http::Method;
use axum::routing::{delete, get, patch, post, put};
use axum::Router;
use tower_http::cors::{AllowHeaders, AllowOrigin, CorsLayer};

use crate::config::StorageConfig;
use crate::routes::{
    admin_delete_blob, admin_delete_session, admin_get_blob, admin_put_blob,
    complete_upload_presigned, exposed_cors_headers, get_blob_presigned, head_blob_presigned,
    head_upload_presigned, healthz, parse_allowed_origins, patch_upload_presigned,
    put_blob_presigned, AppState,
};
use crate::store::DiskStore;

pub fn build_storage_router(cfg: StorageConfig) -> std::io::Result<(Router, AppState)> {
    let store = Arc::new(DiskStore::new(cfg.data_dir.clone())?);
    let state = AppState {
        cfg: Arc::new(cfg.clone()),
        store,
    };

    let mut router = Router::new()
        .route("/healthz", get(healthz))
        .route(
            "/v1/blobs/{session_id}/{bucket}/{media_id}",
            put(put_blob_presigned)
                .get(get_blob_presigned)
                .head(head_blob_presigned),
        )
        .route(
            "/v1/uploads/{session_id}/{bucket}/{media_id}",
            patch(patch_upload_presigned).head(head_upload_presigned),
        )
        .route(
            "/v1/uploads/{session_id}/{bucket}/{media_id}/complete",
            post(complete_upload_presigned),
        )
        .route(
            "/v1/admin/blobs/{session_id}/{bucket}/{media_id}",
            put(admin_put_blob)
                .get(admin_get_blob)
                .delete(admin_delete_blob),
        )
        .route(
            "/v1/admin/sessions/{session_id}",
            delete(admin_delete_session),
        )
        // Uploads stream directly to disk with per-request max_bytes enforcement (O(1) RAM)
        .layer(DefaultBodyLimit::disable())
        .with_state(state.clone());

    let origins = parse_allowed_origins(&cfg.allowed_origins);
    let cors = if origins.is_empty() {
        CorsLayer::new().allow_origin(AllowOrigin::mirror_request())
    } else {
        CorsLayer::new().allow_origin(AllowOrigin::list(origins))
    }
    .allow_credentials(true)
    .allow_methods([
        Method::GET,
        Method::HEAD,
        Method::PUT,
        Method::PATCH,
        Method::POST,
        Method::DELETE,
        Method::OPTIONS,
    ])
    .allow_headers(AllowHeaders::mirror_request())
    .expose_headers(exposed_cors_headers());

    router = router.layer(cors);
    Ok((router, state))
}
