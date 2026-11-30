#![forbid(unsafe_code)]

use proxy_pool_rs::config::parse_cli_args;
use proxy_pool_rs::server::ProxyPoolServer;
use std::process::ExitCode;
use tokio::sync::watch;

#[tokio::main]
async fn main() -> ExitCode {
    let config = match parse_cli_args(std::env::args()) {
        Ok(cfg) => cfg,
        Err(msg) => {
            eprintln!("[proxy_pool_rs] {msg}");
            return ExitCode::from(2);
        }
    };

    if config.upstreams.is_empty() {
        eprintln!("[proxy_pool_rs] No usable upstreams configured.");
        return ExitCode::from(1);
    }

    let upstream_count = config.upstreams.len();
    let sticky_ttl = config.sticky_session_ttl;
    let server = match ProxyPoolServer::bind(config).await {
        Ok(srv) => srv,
        Err(err) => {
            eprintln!("[proxy_pool_rs] failed to bind listener: {err}");
            return ExitCode::from(1);
        }
    };

    if let Ok(addr) = server.socks_local_addr() {
        eprintln!("[proxy_pool_rs] SOCKS5 proxy pool listening on {addr} (upstreams={upstream_count}, sticky_ttl={sticky_ttl}s)");
    }
    if let Ok(Some(stats_addr)) = server.stats_local_addr() {
        eprintln!("[proxy_pool_rs] Stats endpoint on {stats_addr}");
    }

    let (tx, rx) = watch::channel(false);
    tokio::spawn(async move {
        if tokio::signal::ctrl_c().await.is_ok() {
            eprintln!("[proxy_pool_rs] Shutting down...");
            let _ = tx.send(true);
        }
    });

    if let Err(err) = server.serve(rx).await {
        eprintln!("[proxy_pool_rs] server error: {err}");
        return ExitCode::from(1);
    }
    ExitCode::SUCCESS
}
