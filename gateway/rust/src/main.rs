use std::net::SocketAddr;

use agent_tunnel_gateway::build_gateway_app;
use agent_tunnel_gateway::config::GatewayConfig;
use tracing::{error, info};

fn main() {
    let worker_threads: usize = std::env::var("GATEWAY_WORKER_THREADS")
        .ok()
        .and_then(|s| s.parse().ok())
        .filter(|&n| n >= 1 && n <= 16)
        .unwrap_or(2);

    let rt = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(worker_threads)
        .max_blocking_threads(8)
        .enable_all()
        .build()
        .expect("failed to build tokio runtime");

    rt.block_on(async_main());
}

async fn async_main() {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .with_target(false)
        .compact()
        .init();

    let cfg = GatewayConfig::from_env();
    let bind_addr: SocketAddr = format!("{}:{}", cfg.bind_host, cfg.bind_port)
        .parse()
        .unwrap_or_else(|e| {
            error!("Invalid bind address {}:{}: {e}", cfg.bind_host, cfg.bind_port);
            std::process::exit(2);
        });

    let app = match build_gateway_app(cfg, None, None) {
        Ok(a) => a,
        Err(e) => {
            error!("Failed initializing Rust gateway: {e}");
            std::process::exit(1);
        }
    };

    let listener = match tokio::net::TcpListener::bind(bind_addr).await {
        Ok(l) => l,
        Err(e) => {
            error!("Failed binding to {bind_addr}: {e}");
            std::process::exit(1);
        }
    };

    info!("agent-tunnel-gateway (rust) listening on http://{bind_addr}");

    let shutdown = async {
        let ctrl_c = async {
            let _ = tokio::signal::ctrl_c().await;
        };
        #[cfg(unix)]
        let terminate = async {
            if let Ok(mut sig) =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
            {
                sig.recv().await;
            }
        };
        #[cfg(not(unix))]
        let terminate = std::future::pending::<()>();

        tokio::select! {
            _ = ctrl_c => {},
            _ = terminate => {},
        }
        info!("Shutdown signal received; stopping gateway...");
    };

    if let Err(e) = axum::serve(listener, app.router.clone())
        .with_graceful_shutdown(shutdown)
        .await
    {
        error!("Server error: {e}");
    }
    app.shutdown();
}
