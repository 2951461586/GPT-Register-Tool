use serde::Serialize;
use std::collections::{HashMap, HashSet};
use std::io;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{watch, Semaphore};
use tokio::time::timeout;

use crate::config::{PoolConfig, UpstreamSpec};
use crate::protocol::{
    build_socks5_reply, connect_through_upstream, format_utc_iso8601, read_socks5_target,
    read_userpass_session_key, TargetAddr, AUTH_NO_AUTH, AUTH_SUCCESS, AUTH_USERPASS, CMD_CONNECT,
    REP_ADDR_NOT_SUPPORTED, REP_CMD_NOT_SUPPORTED, REP_GENERAL_FAILURE, REP_SUCCEEDED, SOCKS5_VER,
    USERPASS_VER,
};

pub type UpstreamIdentity = (String, String, u16, String, String);

#[derive(Debug, Clone)]
struct UpstreamRuntime {
    spec: UpstreamSpec,
    healthy: bool,
    fail_count: u32,
    success_count: u64,
    total_connections: u64,
    last_check: Option<SystemTime>,
}

impl UpstreamRuntime {
    fn new(spec: UpstreamSpec) -> Self {
        Self {
            spec,
            healthy: true,
            fail_count: 0,
            success_count: 0,
            total_connections: 0,
            last_check: None,
        }
    }

    fn identity(&self) -> UpstreamIdentity {
        (
            self.spec.scheme.clone(),
            self.spec.host.to_ascii_lowercase(),
            self.spec.port,
            self.spec.username.clone(),
            self.spec.password.clone(),
        )
    }

    fn to_stats(&self) -> UpstreamStatsDto {
        UpstreamStatsDto {
            label: self.spec.label.clone(),
            addr: format!("{}:{}", self.spec.host, self.spec.port),
            scheme: self.spec.scheme.clone(),
            priority: self.spec.priority,
            healthy: self.healthy,
            fail_count: self.fail_count,
            success_count: self.success_count,
            total_connections: self.total_connections,
            last_check: self.last_check.map(format_utc_iso8601),
        }
    }
}

#[derive(Debug, Serialize)]
pub struct UpstreamStatsDto {
    pub label: String,
    pub addr: String,
    pub scheme: String,
    pub priority: i32,
    pub healthy: bool,
    pub fail_count: u32,
    pub success_count: u64,
    pub total_connections: u64,
    pub last_check: Option<String>,
}

#[derive(Debug, Serialize)]
pub struct PoolStatsDto {
    pub status: &'static str,
    pub engine: &'static str,
    pub uptime_seconds: f64,
    pub active_connections: u64,
    pub total_connections: u64,
    pub total_errors: u64,
    pub sticky_sessions: usize,
    pub health_probe: &'static str,
    pub upstreams: Vec<UpstreamStatsDto>,
}

struct MutablePool {
    upstreams: Vec<UpstreamRuntime>,
    rr_idx: usize,
    sticky_sessions: HashMap<String, (usize, Instant)>,
}

pub struct ProxyPoolState {
    config: PoolConfig,
    started_at: Instant,
    active_connections: AtomicU64,
    total_connections: AtomicU64,
    total_errors: AtomicU64,
    inner: Mutex<MutablePool>,
}

impl ProxyPoolState {
    pub fn new(config: PoolConfig) -> Self {
        let upstreams = config
            .upstreams
            .iter()
            .cloned()
            .map(UpstreamRuntime::new)
            .collect();
        Self {
            config,
            started_at: Instant::now(),
            active_connections: AtomicU64::new(0),
            total_connections: AtomicU64::new(0),
            total_errors: AtomicU64::new(0),
            inner: Mutex::new(MutablePool {
                upstreams,
                rr_idx: 0,
                sticky_sessions: HashMap::new(),
            }),
        }
    }

    pub fn pick_upstream(
        &self,
        exclude: &HashSet<UpstreamIdentity>,
        sticky_key: &str,
    ) -> Option<(usize, UpstreamSpec, UpstreamIdentity)> {
        let mut guard = self.inner.lock().expect("pool mutex poisoned");
        if guard.upstreams.is_empty() {
            return None;
        }
        let sticky_ttl = self.config.sticky_session_ttl;
        let sticky_enabled = !sticky_key.is_empty() && sticky_ttl > 0.0;
        let now = Instant::now();

        if sticky_enabled {
            if let Some(&(idx, expires)) = guard.sticky_sessions.get(sticky_key) {
                if let Some((spec, ident)) = guard.upstreams.get(idx).and_then(|u| {
                    let ident = u.identity();
                    if expires > now && u.healthy && !exclude.contains(&ident) {
                        Some((u.spec.clone(), ident))
                    } else {
                        None
                    }
                }) {
                    let new_exp = now + Duration::from_secs_f64(sticky_ttl);
                    guard.sticky_sessions.insert(sticky_key.to_string(), (idx, new_exp));
                    return Some((idx, spec, ident));
                }
                guard.sticky_sessions.remove(sticky_key);
            }
        }

        let healthy_indices: Vec<usize> = guard
            .upstreams
            .iter()
            .enumerate()
            .filter(|(_, u)| u.healthy && !exclude.contains(&u.identity()))
            .map(|(i, _)| i)
            .collect();

        let selected_idx = if !healthy_indices.is_empty() {
            let min_pri = healthy_indices
                .iter()
                .map(|&i| guard.upstreams[i].spec.priority)
                .min()
                .unwrap_or(0);
            let tier: Vec<usize> = healthy_indices
                .into_iter()
                .filter(|&i| guard.upstreams[i].spec.priority == min_pri)
                .collect();
            let chosen = tier[guard.rr_idx % tier.len()];
            guard.rr_idx = guard.rr_idx.wrapping_add(1);
            Some(chosen)
        } else {
            let mut candidates: Vec<usize> = guard
                .upstreams
                .iter()
                .enumerate()
                .filter(|(_, u)| !exclude.contains(&u.identity()))
                .map(|(i, _)| i)
                .collect();
            candidates.sort_by_key(|&i| {
                (guard.upstreams[i].fail_count, guard.upstreams[i].spec.priority)
            });
            if candidates.is_empty() {
                None
            } else {
                let chosen = candidates[guard.rr_idx % candidates.len()];
                guard.rr_idx = guard.rr_idx.wrapping_add(1);
                Some(chosen)
            }
        }?;

        if sticky_enabled {
            let exp = now + Duration::from_secs_f64(sticky_ttl);
            guard.sticky_sessions.insert(sticky_key.to_string(), (selected_idx, exp));
            guard.sticky_sessions.retain(|_, (_, e)| *e > now);
        }

        let u = &guard.upstreams[selected_idx];
        Some((selected_idx, u.spec.clone(), u.identity()))
    }

    pub fn apply_health(&self, idx: usize, success: bool, count_connection: bool) -> (bool, bool, u32) {
        let mut guard = self.inner.lock().expect("pool mutex poisoned");
        let threshold = self.config.health_check_fail_threshold.max(1);
        let u = &mut guard.upstreams[idx];
        let was_healthy = u.healthy;
        if success {
            u.fail_count = u.fail_count.saturating_sub(1);
            if count_connection {
                u.success_count += 1;
                u.total_connections += 1;
            }
        } else {
            u.fail_count = (u.fail_count + 1).min(threshold);
            if count_connection {
                u.total_connections += 1;
            }
        }
        if u.healthy {
            u.healthy = u.fail_count < threshold;
        } else {
            u.healthy = u.fail_count == 0;
        }
        u.last_check = Some(SystemTime::now());
        (was_healthy, u.healthy, u.fail_count)
    }

    pub fn drop_sticky_if_bound(&self, sticky_key: &str, idx: usize) {
        if sticky_key.is_empty() {
            return;
        }
        let mut guard = self.inner.lock().expect("pool mutex poisoned");
        if guard.sticky_sessions.get(sticky_key).map(|(i, _)| *i) == Some(idx) {
            guard.sticky_sessions.remove(sticky_key);
        }
    }

    pub fn any_healthy(&self) -> bool {
        let guard = self.inner.lock().expect("pool mutex poisoned");
        guard.upstreams.iter().any(|u| u.healthy)
    }

    pub fn stats_dto(&self) -> PoolStatsDto {
        let guard = self.inner.lock().expect("pool mutex poisoned");
        let uptime = (self.started_at.elapsed().as_secs_f64() * 10.0).round() / 10.0;
        PoolStatsDto {
            status: "running",
            engine: "rust-tokio",
            uptime_seconds: uptime,
            active_connections: self.active_connections.load(Ordering::Relaxed),
            total_connections: self.total_connections.load(Ordering::Relaxed),
            total_errors: self.total_errors.load(Ordering::Relaxed),
            sticky_sessions: guard.sticky_sessions.len(),
            health_probe: "tunnel",
            upstreams: guard.upstreams.iter().map(UpstreamRuntime::to_stats).collect(),
        }
    }

    pub fn upstream_count(&self) -> usize {
        self.inner.lock().expect("pool mutex poisoned").upstreams.len()
    }

    pub fn snapshot_upstreams(&self) -> Vec<(usize, UpstreamSpec)> {
        let guard = self.inner.lock().expect("pool mutex poisoned");
        guard
            .upstreams
            .iter()
            .enumerate()
            .map(|(i, u)| (i, u.spec.clone()))
            .collect()
    }
}

pub struct ProxyPoolServer {
    state: Arc<ProxyPoolState>,
    socks_listener: TcpListener,
    stats_listener: Option<TcpListener>,
}

impl ProxyPoolServer {
    pub async fn bind(config: PoolConfig) -> io::Result<Self> {
        let socks_listener =
            TcpListener::bind((config.listen_host.as_str(), config.listen_port)).await?;
        let stats_listener = if config.stats_port > 0 {
            Some(TcpListener::bind((config.stats_host.as_str(), config.stats_port)).await?)
        } else {
            None
        };
        let state = Arc::new(ProxyPoolState::new(config));
        Ok(Self {
            state,
            socks_listener,
            stats_listener,
        })
    }

    pub fn socks_local_addr(&self) -> io::Result<SocketAddr> {
        self.socks_listener.local_addr()
    }

    pub fn stats_local_addr(&self) -> io::Result<Option<SocketAddr>> {
        self.stats_listener
            .as_ref()
            .map(TcpListener::local_addr)
            .transpose()
    }

    pub fn state(&self) -> Arc<ProxyPoolState> {
        Arc::clone(&self.state)
    }

    pub async fn serve(self, mut shutdown: watch::Receiver<bool>) -> io::Result<()> {
        let health_handle = if self.state.upstream_count() > 0 && self.state.config.health_check_interval > 0.0 {
            let st = Arc::clone(&self.state);
            let sd = shutdown.clone();
            Some(tokio::spawn(async move {
                health_check_loop(st, sd).await;
            }))
        } else {
            None
        };

        let stats_handle = if let Some(listener) = self.stats_listener {
            let st = Arc::clone(&self.state);
            let mut sd = shutdown.clone();
            Some(tokio::spawn(async move {
                loop {
                    tokio::select! {
                        _ = sd.changed() => {
                            if *sd.borrow() {
                                break;
                            }
                        }
                        accept_res = listener.accept() => {
                            if let Ok((stream, _)) = accept_res {
                                let st_clone = Arc::clone(&st);
                                tokio::spawn(async move {
                                    handle_stats_client(stream, st_clone).await;
                                });
                            }
                        }
                    }
                }
            }))
        } else {
            None
        };

        loop {
            tokio::select! {
                _ = shutdown.changed() => {
                    if *shutdown.borrow() {
                        break;
                    }
                }
                accept_res = self.socks_listener.accept() => {
                    match accept_res {
                        Ok((stream, _)) => {
                            let _ = stream.set_nodelay(true);
                            let st = Arc::clone(&self.state);
                            tokio::spawn(async move {
                                if handle_socks_client(stream, Arc::clone(&st)).await.is_err() {
                                    st.total_errors.fetch_add(1, Ordering::Relaxed);
                                }
                            });
                        }
                        Err(err) => {
                            eprintln!("[proxy_pool_rs] accept error: {err}");
                        }
                    }
                }
            }
        }

        if let Some(h) = health_handle {
            h.abort();
        }
        if let Some(h) = stats_handle {
            h.abort();
        }
        Ok(())
    }
}

async fn handle_socks_client(mut client: TcpStream, state: Arc<ProxyPoolState>) -> io::Result<()> {
    let handshake_timeout = Duration::from_secs(10);

    // Phase 1: SOCKS5 greeting
    let mut hdr = [0u8; 2];
    timeout(handshake_timeout, client.read_exact(&mut hdr))
        .await
        .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "greeting timeout"))??;
    if hdr[0] != SOCKS5_VER {
        return Ok(());
    }
    let mut methods = vec![0u8; hdr[1] as usize];
    timeout(handshake_timeout, client.read_exact(&mut methods))
        .await
        .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "methods timeout"))??;

    let session_key = if state.config.sticky_session_ttl > 0.0 && methods.contains(&AUTH_USERPASS) {
        client.write_all(&[SOCKS5_VER, AUTH_USERPASS]).await?;
        client.flush().await?;
        match read_userpass_session_key(&mut client, handshake_timeout).await {
            Some(key) => {
                client.write_all(&[USERPASS_VER, AUTH_SUCCESS]).await?;
                client.flush().await?;
                key
            }
            None => return Ok(()),
        }
    } else {
        client.write_all(&[SOCKS5_VER, AUTH_NO_AUTH]).await?;
        client.flush().await?;
        String::new()
    };

    // Phase 2: CONNECT request
    let mut req_hdr = [0u8; 4];
    timeout(handshake_timeout, client.read_exact(&mut req_hdr))
        .await
        .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "request header timeout"))??;
    if req_hdr[0] != SOCKS5_VER {
        return Ok(());
    }
    if req_hdr[1] != CMD_CONNECT {
        client.write_all(&build_socks5_reply(REP_CMD_NOT_SUPPORTED)).await?;
        client.flush().await?;
        return Ok(());
    }

    let (target, dest_port) = match timeout(handshake_timeout, read_socks5_target(&mut client, req_hdr[3])).await {
        Ok(Ok(parsed)) => parsed,
        _ => {
            client.write_all(&build_socks5_reply(REP_ADDR_NOT_SUPPORTED)).await?;
            client.flush().await?;
            return Ok(());
        }
    };

    // Phase 3: pick upstream and connect with failover across distinct upstream identities
    let connect_timeout = Duration::from_secs_f64(state.config.connect_timeout.max(0.5));
    let mut tried: HashSet<UpstreamIdentity> = HashSet::new();
    let max_attempts = state.upstream_count() + 1;
    let mut connected: Option<(usize, TcpStream)> = None;

    for _ in 0..max_attempts {
        let Some((idx, upstream, ident)) = state.pick_upstream(&tried, &session_key) else {
            break;
        };
        match connect_through_upstream(&upstream, &target, dest_port, connect_timeout).await {
            Ok(up_stream) => {
                connected = Some((idx, up_stream));
                break;
            }
            Err(_) => {
                state.apply_health(idx, false, true);
                state.total_errors.fetch_add(1, Ordering::Relaxed);
                state.drop_sticky_if_bound(&session_key, idx);
                tried.insert(ident);
            }
        }
    }

    let Some((idx, mut upstream_stream)) = connected else {
        client.write_all(&build_socks5_reply(REP_GENERAL_FAILURE)).await?;
        client.flush().await?;
        return Ok(());
    };

    state.apply_health(idx, true, true);
    state.total_connections.fetch_add(1, Ordering::Relaxed);
    state.active_connections.fetch_add(1, Ordering::Relaxed);

    // Phase 4: reply succeeded and relay bidirectionally
    let relay_res = async {
        client.write_all(&build_socks5_reply(REP_SUCCEEDED)).await?;
        client.flush().await?;
        let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream_stream).await;
        Ok::<(), io::Error>(())
    }
    .await;

    state.active_connections.fetch_sub(1, Ordering::Relaxed);
    relay_res
}

async fn health_check_loop(state: Arc<ProxyPoolState>, mut shutdown: watch::Receiver<bool>) {
    let target = TargetAddr::Domain(state.config.health_check_target_host.clone());
    let port = state.config.health_check_target_port;
    let probe_timeout = Duration::from_secs_f64(state.config.health_check_timeout.max(0.5));
    let interval = Duration::from_secs_f64(state.config.health_check_interval.max(0.5));
    let sem = Arc::new(Semaphore::new(16));

    loop {
        if *shutdown.borrow() {
            break;
        }
        let snapshot = state.snapshot_upstreams();
        let mut tasks = Vec::with_capacity(snapshot.len());
        for (idx, upstream) in snapshot {
            let permit_sem = Arc::clone(&sem);
            let st = Arc::clone(&state);
            let tgt = target.clone();
            tasks.push(tokio::spawn(async move {
                let Ok(_permit) = permit_sem.acquire_owned().await else {
                    return;
                };
                let ok = connect_through_upstream(&upstream, &tgt, port, probe_timeout)
                    .await
                    .is_ok();
                let (was_healthy, now_healthy, fail_count) = st.apply_health(idx, ok, false);
                if was_healthy != now_healthy {
                    eprintln!(
                        "[proxy_pool_rs] upstream {} [{}:{}]: {} -> {} (fail_count={})",
                        upstream.label,
                        upstream.host,
                        upstream.port,
                        if was_healthy { "healthy" } else { "unhealthy" },
                        if now_healthy { "healthy" } else { "unhealthy" },
                        fail_count
                    );
                }
            }));
        }
        for handle in tasks {
            let _ = handle.await;
        }

        tokio::select! {
            _ = shutdown.changed() => {
                if *shutdown.borrow() {
                    break;
                }
            }
            _ = tokio::time::sleep(interval) => {}
        }
    }
}

async fn handle_stats_client(mut stream: TcpStream, state: Arc<ProxyPoolState>) {
    let req_timeout = Duration::from_secs(5);
    let mut reader = BufReader::new(&mut stream);
    let mut req_line = String::new();
    if timeout(req_timeout, reader.read_line(&mut req_line))
        .await
        .ok()
        .and_then(|r| r.ok())
        .unwrap_or(0)
        == 0
    {
        return;
    }
    let mut line = String::new();
    loop {
        line.clear();
        let n = timeout(req_timeout, reader.read_line(&mut line))
            .await
            .ok()
            .and_then(|r| r.ok())
            .unwrap_or(0);
        if n == 0 || line == "\r\n" || line == "\n" {
            break;
        }
    }

    let path = req_line.split_whitespace().nth(1).unwrap_or("/");
    let (status, reason, body) = if path == "/health" {
        let healthy = state.any_healthy();
        let code = if healthy { 200 } else { 503 };
        let reason = if healthy { "OK" } else { "Service Unavailable" };
        let json = serde_json::json!({ "healthy": healthy }).to_string();
        (code, reason, json)
    } else {
        let dto = state.stats_dto();
        let json = serde_json::to_string_pretty(&dto).unwrap_or_else(|_| "{}".to_string());
        (200, "OK", json)
    };

    let response = format!(
        "HTTP/1.1 {status} {reason}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
        body.len(),
        body
    );
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::Engine;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    async fn spawn_echo_server() -> (SocketAddr, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let handle = tokio::spawn(async move {
            while let Ok((mut s, _)) = listener.accept().await {
                tokio::spawn(async move {
                    let mut buf = [0u8; 4096];
                    while let Ok(n) = s.read(&mut buf).await {
                        if n == 0 {
                            break;
                        }
                        if s.write_all(&buf[..n]).await.is_err() {
                            break;
                        }
                    }
                });
            }
        });
        (addr, handle)
    }

    async fn spawn_http_connect_proxy(
        expected_auth: Option<&'static str>,
    ) -> (SocketAddr, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let handle = tokio::spawn(async move {
            while let Ok((mut client, _)) = listener.accept().await {
                tokio::spawn(async move {
                    let mut reader = BufReader::new(&mut client);
                    let mut req_line = String::new();
                    if reader.read_line(&mut req_line).await.unwrap_or(0) == 0 {
                        return;
                    }
                    let authority = req_line.split_whitespace().nth(1).unwrap_or("").to_string();
                    let mut auth_ok = expected_auth.is_none();
                    let mut line = String::new();
                    loop {
                        line.clear();
                        if reader.read_line(&mut line).await.unwrap_or(0) == 0
                            || line == "\r\n"
                            || line == "\n"
                        {
                            break;
                        }
                        if let Some(exp) = expected_auth {
                            if line.to_ascii_lowercase().starts_with("proxy-authorization:")
                                && line.contains(exp)
                            {
                                auth_ok = true;
                            }
                        }
                    }
                    if !auth_ok {
                        let _ = client
                            .write_all(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                            .await;
                        return;
                    }
                    if let Ok(mut target) = TcpStream::connect(&authority).await {
                        let _ = client
                            .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                            .await;
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut target).await;
                    } else {
                        let _ = client.write_all(b"HTTP/1.1 502 Bad Gateway\r\n\r\n").await;
                    }
                });
            }
        });
        (addr, handle)
    }

    async fn socks5_echo_via_pool(
        pool_addr: SocketAddr,
        echo_addr: SocketAddr,
        sticky_user: Option<&str>,
        payload: &[u8],
    ) -> Vec<u8> {
        let mut s = TcpStream::connect(pool_addr).await.unwrap();
        if let Some(user) = sticky_user {
            s.write_all(&[SOCKS5_VER, 0x02, AUTH_NO_AUTH, AUTH_USERPASS])
                .await
                .unwrap();
            let mut g = [0u8; 2];
            s.read_exact(&mut g).await.unwrap();
            assert_eq!(g, [SOCKS5_VER, AUTH_USERPASS]);
            let mut auth = vec![USERPASS_VER, user.len() as u8];
            auth.extend_from_slice(user.as_bytes());
            auth.push(1);
            auth.push(b'x');
            s.write_all(&auth).await.unwrap();
            let mut ar = [0u8; 2];
            s.read_exact(&mut ar).await.unwrap();
            assert_eq!(ar, [USERPASS_VER, AUTH_SUCCESS]);
        } else {
            s.write_all(&[SOCKS5_VER, 0x01, AUTH_NO_AUTH]).await.unwrap();
            let mut g = [0u8; 2];
            s.read_exact(&mut g).await.unwrap();
            assert_eq!(g, [SOCKS5_VER, AUTH_NO_AUTH]);
        }

        let ip = match echo_addr.ip() {
            std::net::IpAddr::V4(v4) => v4.octets(),
            _ => panic!("expected ipv4"),
        };
        let mut req = vec![SOCKS5_VER, CMD_CONNECT, 0x00, 0x01];
        req.extend_from_slice(&ip);
        req.extend_from_slice(&echo_addr.port().to_be_bytes());
        s.write_all(&req).await.unwrap();

        let mut rep = [0u8; 10];
        s.read_exact(&mut rep).await.unwrap();
        assert_eq!(rep[1], REP_SUCCEEDED);

        s.write_all(payload).await.unwrap();
        let mut out = vec![0u8; payload.len()];
        s.read_exact(&mut out).await.unwrap();
        out
    }

    #[tokio::test]
    async fn socks5_relays_through_http_connect_upstream_and_serves_stats() {
        let (echo_addr, _echo_h) = spawn_echo_server().await;
        let expected_b64 = base64::engine::general_purpose::STANDARD.encode(b"alice:secret123");
        let expected_leaked: &'static str = Box::leak(expected_b64.into_boxed_str());
        let (proxy_addr, _proxy_h) = spawn_http_connect_proxy(Some(expected_leaked)).await;

        let mut cfg = PoolConfig::default();
        cfg.listen_port = 0;
        cfg.stats_port = 0;
        cfg.health_check_interval = 0.0; // disable periodic probe for deterministic test
        cfg.sticky_session_ttl = 60.0;
        cfg.upstreams.push(UpstreamSpec {
            host: proxy_addr.ip().to_string(),
            port: proxy_addr.port(),
            username: "alice".to_string(),
            password: "secret123".to_string(),
            label: "http://alice:***@127.0.0.1".to_string(),
            priority: 0,
            scheme: "http".to_string(),
        });

        let server = ProxyPoolServer::bind(cfg).await.unwrap();
        let pool_addr = server.socks_local_addr().unwrap();
        let state = server.state();
        let (tx, rx) = watch::channel(false);
        let srv_handle = tokio::spawn(async move {
            let _ = server.serve(rx).await;
        });

        let echoed = socks5_echo_via_pool(pool_addr, echo_addr, Some("acct-1"), b"hello-rust-pool").await;
        assert_eq!(echoed, b"hello-rust-pool");

        let stats = state.stats_dto();
        assert_eq!(stats.status, "running");
        assert_eq!(stats.engine, "rust-tokio");
        assert_eq!(stats.total_connections, 1);
        assert_eq!(stats.sticky_sessions, 1);
        assert_eq!(stats.upstreams.len(), 1);
        assert_eq!(stats.upstreams[0].success_count, 1);
        assert!(!stats.upstreams[0].label.contains("secret123"));

        let _ = tx.send(true);
        let _ = srv_handle.await;
    }

    #[tokio::test]
    async fn failover_skips_dead_upstream_and_reaches_backup() {
        let (echo_addr, _echo_h) = spawn_echo_server().await;
        let (good_proxy, _proxy_h) = spawn_http_connect_proxy(None).await;

        // Bind then drop a listener so we have a guaranteed-refused local port
        let dead_port = {
            let tmp = TcpListener::bind("127.0.0.1:0").await.unwrap();
            tmp.local_addr().unwrap().port()
        };

        let mut cfg = PoolConfig::default();
        cfg.listen_port = 0;
        cfg.stats_port = 0;
        cfg.health_check_interval = 0.0;
        cfg.connect_timeout = 2.0;
        cfg.upstreams.push(UpstreamSpec {
            host: "127.0.0.1".to_string(),
            port: dead_port,
            username: String::new(),
            password: String::new(),
            label: "dead-primary".to_string(),
            priority: 0,
            scheme: "http".to_string(),
        });
        cfg.upstreams.push(UpstreamSpec {
            host: good_proxy.ip().to_string(),
            port: good_proxy.port(),
            username: String::new(),
            password: String::new(),
            label: "good-backup".to_string(),
            priority: 1,
            scheme: "http".to_string(),
        });

        let server = ProxyPoolServer::bind(cfg).await.unwrap();
        let pool_addr = server.socks_local_addr().unwrap();
        let state = server.state();
        let (tx, rx) = watch::channel(false);
        let srv_handle = tokio::spawn(async move {
            let _ = server.serve(rx).await;
        });

        let echoed = socks5_echo_via_pool(pool_addr, echo_addr, None, b"failover-ok").await;
        assert_eq!(echoed, b"failover-ok");

        let stats = state.stats_dto();
        assert_eq!(stats.upstreams[0].fail_count, 1);
        assert_eq!(stats.upstreams[1].success_count, 1);

        let _ = tx.send(true);
        let _ = srv_handle.await;
    }

    #[test]
    fn health_hysteresis_requires_consecutive_failures_and_recovery() {
        let mut cfg = PoolConfig::default();
        cfg.health_check_fail_threshold = 3;
        cfg.upstreams.push(UpstreamSpec {
            host: "127.0.0.1".to_string(),
            port: 1080,
            username: String::new(),
            password: String::new(),
            label: "u1".to_string(),
            priority: 0,
            scheme: "socks5".to_string(),
        });
        let st = ProxyPoolState::new(cfg);

        assert_eq!(st.apply_health(0, false, false), (true, true, 1));
        assert_eq!(st.apply_health(0, false, false), (true, true, 2));
        assert_eq!(st.apply_health(0, false, false), (true, false, 3));
        // Single success does not immediately resurrect
        assert_eq!(st.apply_health(0, true, false), (false, false, 2));
        assert_eq!(st.apply_health(0, true, false), (false, false, 1));
        assert_eq!(st.apply_health(0, true, false), (false, true, 0));
    }

    #[test]
    fn redact_label_strips_passwords() {
        assert_eq!(
            crate::config::redact_label("http://alice:p@ssw0rd@proxy.example:8080"),
            "http://alice:***@proxy.example:8080"
        );
        assert_eq!(
            crate::config::redact_label("socks5://user:secret@127.0.0.1:1080"),
            "socks5://user:***@127.0.0.1:1080"
        );
    }
}
