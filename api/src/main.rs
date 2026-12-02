use std::net::SocketAddr;

use monitoring_api::{build_router, AppState, Config};

#[tokio::main]
async fn main() {
    let config = Config::from_env();
    if config.api_token.is_empty() {
        println!("WARNING: API_TOKEN is not set -- all POSTs will fail");
    }

    let addr_str = format!("{}:{}", config.host, config.port);
    let listener = tokio::net::TcpListener::bind(&addr_str)
        .await
        .unwrap_or_else(|e| panic!("failed to bind {addr_str}: {e}"));

    println!(
        "monitoring-api listening on {}:{} repo={} data_dir={}",
        config.host,
        config.port,
        config.repo_dir.display(),
        config.data_dir.display(),
    );

    let app = build_router(AppState::new(config));
    axum::serve(
        listener,
        app.into_make_service_with_connect_info::<SocketAddr>(),
    )
    .with_graceful_shutdown(shutdown_signal())
    .await
    .expect("server error");
}

async fn shutdown_signal() {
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
}
