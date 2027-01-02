use std::net::SocketAddr;
use std::time::Duration;

use agent_tunnel_storage::build_storage_router;
use agent_tunnel_storage::config::StorageConfig;
use tracing::{info, warn};
use tracing_subscriber::EnvFilter;

#[tokio::main]
async fn main() {
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::fmt().with_env_filter(filter).init();

    let cfg = StorageConfig::from_env();
    if cfg.secret.is_empty() {
        warn!("STORAGE_SECRET is empty — all presigned & admin requests will return 503 until configured");
    }
    let bind_addr: SocketAddr = format!("{}:{}", cfg.bind_host, cfg.bind_port)
        .parse()
        .expect("Invalid STORAGE_BIND_HOST:STORAGE_BIND_PORT");

    let orphan_ttl = Duration::from_secs(cfg.orphan_upload_ttl_sec);
    let (router, state) = build_storage_router(cfg.clone()).expect("Failed to initialize storage dir");

    // Background orphan .part upload sweeper (runs hourly)
    let sweep_store = state.store.clone();
    let sweeper = tokio::spawn(async move {
        let mut interval = tokio::time::interval(Duration::from_secs(3600));
        loop {
            interval.tick().await;
            let removed = sweep_store.sweep_orphan_parts(orphan_ttl).await;
            if removed > 0 {
                info!("Swept {removed} stale .part upload(s)");
            }
        }
    });

    info!(
        "agent-tunnel-storage listening on http://{bind_addr} (data_dir={})",
        cfg.data_dir.display()
    );
    let listener = tokio::net::TcpListener::bind(bind_addr)
        .await
        .expect("Failed to bind storage listener");

    axum::serve(listener, router)
        .with_graceful_shutdown(shutdown_signal())
        .await
        .expect("Storage server error");

    sweeper.abort();
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        use tokio::signal::unix::{signal, SignalKind};
        if let Ok(mut sig) = signal(SignalKind::terminate()) {
            sig.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();

    tokio::select! {
        _ = ctrl_c => {},
        _ = terminate => {},
    }
}
