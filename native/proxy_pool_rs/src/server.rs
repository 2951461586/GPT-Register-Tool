use base64::Engine;
use serde::Serialize;
use std::collections::{HashMap, HashSet, VecDeque};
use std::io;
use std::net::SocketAddr;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{watch, Semaphore};
use tokio::time::timeout;

use crate::config::{host_matches_blocked, PoolConfig, UpstreamSpec};
use crate::protocol::{
    build_socks5_reply, connect_through_chain, format_utc_iso8601, probe_edge_through_upstream,
    read_socks5_target, read_userpass_credentials, TargetAddr, UpstreamStream, AUTH_NO_AUTH,
    AUTH_SUCCESS, AUTH_USERPASS, CMD_CONNECT, REP_ADDR_NOT_SUPPORTED, REP_CMD_NOT_SUPPORTED,
    REP_CONN_REFUSED, REP_GENERAL_FAILURE, REP_NOT_ALLOWED, REP_SUCCEEDED, SOCKS5_VER,
    USERPASS_VER,
};

const MAX_DEST_STATS: usize = 512;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PinnedUpstream {
    pub idx: usize,
    pub username: Option<String>,
    pub password: Option<String>,
}

fn decode_pin_token(token: &str) -> Option<String> {
    if token == "~" {
        return Some(String::new());
    }
    if token.is_empty() {
        return None;
    }
    let bytes = base64::engine::general_purpose::URL_SAFE_NO_PAD
        .decode(token.as_bytes())
        .ok()?;
    String::from_utf8(bytes).ok()
}

/// Parse a deterministic upstream slot pin (`"pin-0"` or `"pin-0.<b64url>"` + optional `"p.<b64url>"`).
pub fn parse_pinned_upstream(sticky_key: &str, sticky_pwd: &str) -> Option<PinnedUpstream> {
    let rest = sticky_key.strip_prefix("pin-")?;
    let (idx_str, username) = match rest.split_once('.') {
        Some((idx_part, user_token)) => (idx_part, Some(decode_pin_token(user_token)?)),
        None => (rest, None),
    };
    let idx = idx_str.parse::<usize>().ok()?;
    let password = match sticky_pwd.strip_prefix("p.") {
        Some(pwd_token) => Some(decode_pin_token(pwd_token)?),
        None => None,
    };
    Some(PinnedUpstream {
        idx,
        username,
        password,
    })
}

/// Parse a deterministic upstream slot pin (`"pin-0"`, `"pin-1"`, ...) from a SOCKS5 sticky key.
pub fn parse_pinned_upstream_index(sticky_key: &str) -> Option<usize> {
    parse_pinned_upstream(sticky_key, "").map(|pin| pin.idx)
}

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

#[derive(Debug, Clone, Default)]
struct DestTraffic {
    upload_bytes: u64,
    download_bytes: u64,
    connections: u64,
    failed_connections: u64,
    blocked_connections: u64,
    retries: u64,
    recovered_connections: u64,
}

#[derive(Debug, Serialize)]
pub struct DestTrafficDto {
    pub target: String,
    pub upload_bytes: u64,
    pub download_bytes: u64,
    pub total_bytes: u64,
    pub connections: u64,
    pub failed_connections: u64,
    pub blocked_connections: u64,
    pub retries: u64,
    pub recovered_connections: u64,
}

#[derive(Debug, Serialize)]
pub struct TrafficSnapshotDto {
    pub upload_bytes: u64,
    pub download_bytes: u64,
    pub total_bytes: u64,
    pub connections: u64,
    pub failed_connections: u64,
    pub blocked_connections: u64,
    pub connect_retry_count: u64,
    pub recovered_connection_count: u64,
    pub destinations: Vec<DestTrafficDto>,
}

#[derive(Debug, Serialize)]
pub struct PoolStatsDto {
    pub status: &'static str,
    pub engine: &'static str,
    pub uptime_seconds: f64,
    pub active_connections: u64,
    pub total_connections: u64,
    pub total_errors: u64,
    pub blocked_connections: u64,
    pub sticky_sessions: usize,
    pub health_probe: &'static str,
    pub upstreams: Vec<UpstreamStatsDto>,
}

struct RoutingPool {
    upstreams: Vec<UpstreamRuntime>,
    rr_idx: usize,
    sticky_sessions: HashMap<String, (usize, Instant)>,
}

struct TrafficPool {
    dest_order: VecDeque<String>,
    dest_stats: HashMap<String, DestTraffic>,
}

pub struct ProxyPoolState {
    config: PoolConfig,
    started_at: Instant,
    active_connections: AtomicU64,
    total_connections: AtomicU64,
    total_errors: AtomicU64,
    blocked_connections: AtomicU64,
    routing: Mutex<RoutingPool>,
    traffic: Mutex<TrafficPool>,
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
            blocked_connections: AtomicU64::new(0),
            routing: Mutex::new(RoutingPool {
                upstreams,
                rr_idx: 0,
                sticky_sessions: HashMap::new(),
            }),
            traffic: Mutex::new(TrafficPool {
                dest_order: VecDeque::new(),
                dest_stats: HashMap::new(),
            }),
        }
    }

    fn update_dest<F: FnOnce(&mut DestTraffic)>(&self, target: &str, f: F) {
        let mut guard = self.traffic.lock().expect("traffic mutex poisoned");
        if !guard.dest_stats.contains_key(target) {
            if guard.dest_stats.len() >= MAX_DEST_STATS {
                if let Some(oldest) = guard.dest_order.pop_front() {
                    guard.dest_stats.remove(&oldest);
                }
            }
            guard.dest_order.push_back(target.to_string());
            guard
                .dest_stats
                .insert(target.to_string(), DestTraffic::default());
        }
        if let Some(entry) = guard.dest_stats.get_mut(target) {
            f(entry);
        }
    }

    pub fn traffic_snapshot(&self) -> TrafficSnapshotDto {
        let guard = self.traffic.lock().expect("traffic mutex poisoned");
        let mut items: Vec<DestTrafficDto> = guard
            .dest_stats
            .iter()
            .map(|(target, st)| DestTrafficDto {
                target: target.clone(),
                upload_bytes: st.upload_bytes,
                download_bytes: st.download_bytes,
                total_bytes: st.upload_bytes + st.download_bytes,
                connections: st.connections,
                failed_connections: st.failed_connections,
                blocked_connections: st.blocked_connections,
                retries: st.retries,
                recovered_connections: st.recovered_connections,
            })
            .collect();
        items.sort_by(|a, b| {
            (b.total_bytes, b.blocked_connections, b.connections).cmp(&(
                a.total_bytes,
                a.blocked_connections,
                a.connections,
            ))
        });
        let upload: u64 = items.iter().map(|r| r.upload_bytes).sum();
        let download: u64 = items.iter().map(|r| r.download_bytes).sum();
        TrafficSnapshotDto {
            upload_bytes: upload,
            download_bytes: download,
            total_bytes: upload + download,
            connections: items.iter().map(|r| r.connections).sum(),
            failed_connections: items.iter().map(|r| r.failed_connections).sum(),
            blocked_connections: items.iter().map(|r| r.blocked_connections).sum(),
            connect_retry_count: items.iter().map(|r| r.retries).sum(),
            recovered_connection_count: items.iter().map(|r| r.recovered_connections).sum(),
            destinations: items,
        }
    }

    pub fn pick_pinned_upstream(
        &self,
        sticky_key: &str,
        sticky_pwd: &str,
    ) -> Option<(usize, UpstreamSpec, UpstreamIdentity)> {
        let pin = parse_pinned_upstream(sticky_key, sticky_pwd)?;
        let guard = self.routing.lock().expect("routing mutex poisoned");
        let u = guard.upstreams.get(pin.idx)?;
        let mut spec = u.spec.clone();
        if let Some(username) = pin.username {
            spec.username = username;
        }
        if let Some(password) = pin.password {
            spec.password = password;
        }
        let ident = (
            spec.scheme.clone(),
            spec.host.to_ascii_lowercase(),
            spec.port,
            spec.username.clone(),
            spec.password.clone(),
        );
        Some((pin.idx, spec, ident))
    }

    pub fn pick_upstream(
        &self,
        exclude: &HashSet<UpstreamIdentity>,
        sticky_key: &str,
    ) -> Option<(usize, UpstreamSpec, UpstreamIdentity)> {
        if sticky_key.starts_with("pin-") {
            let (idx, spec, ident) = self.pick_pinned_upstream(sticky_key, "")?;
            if exclude.contains(&ident) {
                return None;
            }
            return Some((idx, spec, ident));
        }
        let mut guard = self.routing.lock().expect("routing mutex poisoned");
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
                    guard
                        .sticky_sessions
                        .insert(sticky_key.to_string(), (idx, new_exp));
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
                (
                    guard.upstreams[i].fail_count,
                    guard.upstreams[i].spec.priority,
                )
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
            guard
                .sticky_sessions
                .insert(sticky_key.to_string(), (selected_idx, exp));
            guard.sticky_sessions.retain(|_, (_, e)| *e > now);
        }

        let u = &guard.upstreams[selected_idx];
        Some((selected_idx, u.spec.clone(), u.identity()))
    }

    pub fn apply_health(
        &self,
        idx: usize,
        success: bool,
        count_connection: bool,
    ) -> (bool, bool, u32) {
        let mut guard = self.routing.lock().expect("routing mutex poisoned");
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
        let mut guard = self.routing.lock().expect("routing mutex poisoned");
        if guard.sticky_sessions.get(sticky_key).map(|(i, _)| *i) == Some(idx) {
            guard.sticky_sessions.remove(sticky_key);
        }
    }

    pub fn any_healthy(&self) -> bool {
        let guard = self.routing.lock().expect("routing mutex poisoned");
        guard.upstreams.iter().any(|u| u.healthy)
    }

    pub fn stats_dto(&self) -> PoolStatsDto {
        let guard = self.routing.lock().expect("routing mutex poisoned");
        let uptime = (self.started_at.elapsed().as_secs_f64() * 10.0).round() / 10.0;
        PoolStatsDto {
            status: "running",
            engine: "rust-tokio",
            uptime_seconds: uptime,
            active_connections: self.active_connections.load(Ordering::Relaxed),
            total_connections: self.total_connections.load(Ordering::Relaxed),
            total_errors: self.total_errors.load(Ordering::Relaxed),
            blocked_connections: self.blocked_connections.load(Ordering::Relaxed),
            sticky_sessions: guard.sticky_sessions.len(),
            health_probe: if self.config.health_edge_probe { "edge" } else { "tunnel" },
            upstreams: guard
                .upstreams
                .iter()
                .map(UpstreamRuntime::to_stats)
                .collect(),
        }
    }

    pub fn upstream_count(&self) -> usize {
        self.routing
            .lock()
            .expect("routing mutex poisoned")
            .upstreams
            .len()
    }

    pub fn snapshot_upstreams(&self) -> Vec<(usize, UpstreamSpec)> {
        let guard = self.routing.lock().expect("routing mutex poisoned");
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
        let stats_listener = if config.should_bind_stats() {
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
        let health_handle =
            if self.state.upstream_count() > 0 && self.state.config.health_check_interval > 0.0 {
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

    let (session_key, session_pwd) =
        if state.config.sticky_session_ttl > 0.0 && methods.contains(&AUTH_USERPASS) {
            client.write_all(&[SOCKS5_VER, AUTH_USERPASS]).await?;
            client.flush().await?;
            match read_userpass_credentials(&mut client, handshake_timeout).await {
                Some(creds) => {
                    client.write_all(&[USERPASS_VER, AUTH_SUCCESS]).await?;
                    client.flush().await?;
                    creds
                }
                None => return Ok(()),
            }
        } else {
            client.write_all(&[SOCKS5_VER, AUTH_NO_AUTH]).await?;
            client.flush().await?;
            (String::new(), String::new())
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
        client
            .write_all(&build_socks5_reply(REP_CMD_NOT_SUPPORTED))
            .await?;
        client.flush().await?;
        return Ok(());
    }

    let (target, dest_port) = match timeout(
        handshake_timeout,
        read_socks5_target(&mut client, req_hdr[3]),
    )
    .await
    {
        Ok(Ok(parsed)) => parsed,
        _ => {
            client
                .write_all(&build_socks5_reply(REP_ADDR_NOT_SUPPORTED))
                .await?;
            client.flush().await?;
            return Ok(());
        }
    };

    let dest_host = target.host_string();
    let dest_label = format!("{dest_host}:{dest_port}");
    if !state.config.blocked_hosts.is_empty()
        && host_matches_blocked(&dest_host, &state.config.blocked_hosts)
    {
        state.blocked_connections.fetch_add(1, Ordering::Relaxed);
        state.update_dest(&dest_label, |d| d.blocked_connections += 1);
        client
            .write_all(&build_socks5_reply(REP_NOT_ALLOWED))
            .await?;
        client.flush().await?;
        return Ok(());
    }

    state.update_dest(&dest_label, |d| d.connections += 1);

    // Phase 3: pick upstream and connect (chained through hop_proxy when configured)
    let connect_timeout = Duration::from_secs_f64(state.config.connect_timeout.max(0.5));
    let hop = state.config.hop_proxy.as_ref();
    let upstream_total = state.upstream_count();
    let is_pinned = session_key.starts_with("pin-");
    let mut connected: Option<(usize, UpstreamStream)> = None;

    if upstream_total == 1 || is_pinned {
        let max_attempts = 1 + state.config.connect_retries;
        let selected = if is_pinned {
            state.pick_pinned_upstream(&session_key, &session_pwd)
        } else {
            let empty_tried = HashSet::new();
            state.pick_upstream(&empty_tried, &session_key)
        };
        if let Some((idx, upstream, _ident)) = selected {
            for attempt in 0..max_attempts {
                match connect_through_chain(hop, &upstream, &target, dest_port, connect_timeout)
                    .await
                {
                    Ok(up_stream) => {
                        if attempt > 0 {
                            state.update_dest(&dest_label, |d| d.recovered_connections += 1);
                        }
                        connected = Some((idx, up_stream));
                        break;
                    }
                    Err(_) => {
                        state.apply_health(idx, false, true);
                        state.total_errors.fetch_add(1, Ordering::Relaxed);
                        if attempt + 1 < max_attempts {
                            state.update_dest(&dest_label, |d| d.retries += 1);
                            tokio::time::sleep(Duration::from_millis(250 * u64::from(attempt + 1)))
                                .await;
                        }
                    }
                }
            }
        }
    } else {
        let mut tried: HashSet<UpstreamIdentity> = HashSet::new();
        let max_attempts = upstream_total + 1;
        for _ in 0..max_attempts {
            let Some((idx, upstream, ident)) = state.pick_upstream(&tried, &session_key) else {
                break;
            };
            match connect_through_chain(hop, &upstream, &target, dest_port, connect_timeout).await {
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
    }

    let Some((idx, upstream_stream)) = connected else {
        state.update_dest(&dest_label, |d| d.failed_connections += 1);
        let rep = if upstream_total == 1 || is_pinned || hop.is_some() {
            REP_CONN_REFUSED
        } else {
            REP_GENERAL_FAILURE
        };
        client.write_all(&build_socks5_reply(rep)).await?;
        client.flush().await?;
        return Ok(());
    };

    state.apply_health(idx, true, true);
    state.total_connections.fetch_add(1, Ordering::Relaxed);
    state.active_connections.fetch_add(1, Ordering::Relaxed);

    // Phase 4: reply succeeded and relay bidirectionally with per-chunk byte accounting
    let relay_res = async {
        client.write_all(&build_socks5_reply(REP_SUCCEEDED)).await?;
        client.flush().await?;
        let (mut cr, mut cw) = client.into_split();
        let (mut ur, mut uw) = tokio::io::split(upstream_stream);
        let st_up = Arc::clone(&state);
        let st_dn = Arc::clone(&state);
        let lbl_up = dest_label.clone();
        let lbl_dn = dest_label;
        let up_fut = async move {
            let mut buf = [0u8; 65536];
            while let Ok(n) = cr.read(&mut buf).await {
                if n == 0 {
                    break;
                }
                if uw.write_all(&buf[..n]).await.is_err() {
                    break;
                }
                st_up.update_dest(&lbl_up, |d| d.upload_bytes += n as u64);
            }
            let _ = uw.shutdown().await;
        };
        let dn_fut = async move {
            let mut buf = [0u8; 65536];
            while let Ok(n) = ur.read(&mut buf).await {
                if n == 0 {
                    break;
                }
                if cw.write_all(&buf[..n]).await.is_err() {
                    break;
                }
                st_dn.update_dest(&lbl_dn, |d| d.download_bytes += n as u64);
            }
            let _ = cw.shutdown().await;
        };
        tokio::join!(up_fut, dn_fut);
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
                let ok = if st.config.health_edge_probe {
                    probe_edge_through_upstream(
                        st.config.hop_proxy.as_ref(),
                        &upstream,
                        &st.config.health_edge_target_host,
                        443,
                        &st.config.health_edge_target_path,
                        probe_timeout,
                    )
                    .await
                    .ok
                } else {
                    connect_through_chain(
                        st.config.hop_proxy.as_ref(),
                        &upstream,
                        &tgt,
                        port,
                        probe_timeout,
                    )
                    .await
                    .is_ok()
                };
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
    } else if path == "/traffic" {
        let dto = state.traffic_snapshot();
        let json = serde_json::to_string(&dto).unwrap_or_else(|_| "{}".to_string());
        (200, "OK", json)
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
                            if line
                                .to_ascii_lowercase()
                                .starts_with("proxy-authorization:")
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
            s.write_all(&[SOCKS5_VER, 0x01, AUTH_NO_AUTH])
                .await
                .unwrap();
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

        let echoed =
            socks5_echo_via_pool(pool_addr, echo_addr, Some("acct-1"), b"hello-rust-pool").await;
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

    async fn spawn_socks5_proxy(
        expected_auth: Option<(&'static str, &'static str)>,
    ) -> (SocketAddr, tokio::task::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let handle = tokio::spawn(async move {
            while let Ok((mut client, _)) = listener.accept().await {
                tokio::spawn(async move {
                    let mut hdr = [0u8; 2];
                    if client.read_exact(&mut hdr).await.is_err() {
                        return;
                    }
                    let mut methods = vec![0u8; hdr[1] as usize];
                    if client.read_exact(&mut methods).await.is_err() {
                        return;
                    }
                    if let Some((exp_u, exp_p)) = expected_auth {
                        if !methods.contains(&AUTH_USERPASS) {
                            let _ = client.write_all(&[SOCKS5_VER, 0xFF]).await;
                            return;
                        }
                        let _ = client.write_all(&[SOCKS5_VER, AUTH_USERPASS]).await;
                        let mut uhdr = [0u8; 2];
                        if client.read_exact(&mut uhdr).await.is_err() {
                            return;
                        }
                        let mut u = vec![0u8; uhdr[1] as usize];
                        if client.read_exact(&mut u).await.is_err() {
                            return;
                        }
                        let mut plen = [0u8; 1];
                        if client.read_exact(&mut plen).await.is_err() {
                            return;
                        }
                        let mut p = vec![0u8; plen[0] as usize];
                        if client.read_exact(&mut p).await.is_err() {
                            return;
                        }
                        if u != exp_u.as_bytes() || p != exp_p.as_bytes() {
                            let _ = client.write_all(&[USERPASS_VER, 0x01]).await;
                            return;
                        }
                        let _ = client.write_all(&[USERPASS_VER, AUTH_SUCCESS]).await;
                    } else {
                        let _ = client.write_all(&[SOCKS5_VER, AUTH_NO_AUTH]).await;
                    }
                    let mut req_hdr = [0u8; 4];
                    if client.read_exact(&mut req_hdr).await.is_err() {
                        return;
                    }
                    let Ok((target, port)) = read_socks5_target(&mut client, req_hdr[3]).await
                    else {
                        return;
                    };
                    if let Ok(mut remote) =
                        TcpStream::connect((target.host_string().as_str(), port)).await
                    {
                        let _ = client.write_all(&build_socks5_reply(REP_SUCCEEDED)).await;
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut remote).await;
                    } else {
                        let _ = client
                            .write_all(&build_socks5_reply(REP_CONN_REFUSED))
                            .await;
                    }
                });
            }
        });
        (addr, handle)
    }

    async fn socks5_connect_domain_reply(pool_addr: SocketAddr, host: &str, port: u16) -> u8 {
        let mut s = TcpStream::connect(pool_addr).await.unwrap();
        s.write_all(&[SOCKS5_VER, 0x01, AUTH_NO_AUTH])
            .await
            .unwrap();
        let mut g = [0u8; 2];
        s.read_exact(&mut g).await.unwrap();
        let mut req = vec![SOCKS5_VER, CMD_CONNECT, 0x00, 0x03, host.len() as u8];
        req.extend_from_slice(host.as_bytes());
        req.extend_from_slice(&port.to_be_bytes());
        s.write_all(&req).await.unwrap();
        let mut rep = [0u8; 10];
        s.read_exact(&mut rep).await.unwrap();
        rep[1]
    }

    #[tokio::test]
    async fn two_hop_chaining_works_across_all_http_and_socks5_combinations() {
        let (echo_addr, _echo_h) = spawn_echo_server().await;
        let hop_b64: &'static str = Box::leak(
            base64::engine::general_purpose::STANDARD
                .encode(b"hopu:hopp")
                .into_boxed_str(),
        );
        let up_b64: &'static str = Box::leak(
            base64::engine::general_purpose::STANDARD
                .encode(b"upu:upp")
                .into_boxed_str(),
        );

        for (hop_scheme, up_scheme) in [
            ("socks5", "socks5"),
            ("http", "socks5"),
            ("socks5", "http"),
            ("http", "http"),
        ] {
            let (hop_addr, _hh) = if hop_scheme == "socks5" {
                spawn_socks5_proxy(Some(("hopu", "hopp"))).await
            } else {
                spawn_http_connect_proxy(Some(hop_b64)).await
            };
            let (up_addr, _uh) = if up_scheme == "socks5" {
                spawn_socks5_proxy(Some(("upu", "upp"))).await
            } else {
                spawn_http_connect_proxy(Some(up_b64)).await
            };

            let mut cfg = PoolConfig::default();
            cfg.listen_port = 0;
            cfg.stats_port = 0;
            cfg.enable_stats = Some(true);
            cfg.health_check_interval = 0.0;
            cfg.connect_timeout = 3.0;
            cfg.hop_proxy = Some(UpstreamSpec {
                host: hop_addr.ip().to_string(),
                port: hop_addr.port(),
                username: "hopu".to_string(),
                password: "hopp".to_string(),
                label: format!("{hop_scheme}://hopu:***@127.0.0.1"),
                priority: 0,
                scheme: hop_scheme.to_string(),
            });
            cfg.upstreams.push(UpstreamSpec {
                host: up_addr.ip().to_string(),
                port: up_addr.port(),
                username: "upu".to_string(),
                password: "upp".to_string(),
                label: format!("{up_scheme}://upu:***@127.0.0.1"),
                priority: 0,
                scheme: up_scheme.to_string(),
            });

            let server = ProxyPoolServer::bind(cfg).await.unwrap();
            let pool_addr = server.socks_local_addr().unwrap();
            let state = server.state();
            let (tx, rx) = watch::channel(false);
            let srv_h = tokio::spawn(async move {
                let _ = server.serve(rx).await;
            });

            let payload = format!("two-hop-{hop_scheme}-{up_scheme}");
            let echoed = socks5_echo_via_pool(pool_addr, echo_addr, None, payload.as_bytes()).await;
            assert_eq!(echoed, payload.as_bytes());
            let snap = state.traffic_snapshot();
            assert_eq!(snap.upload_bytes, payload.len() as u64);
            assert_eq!(snap.download_bytes, payload.len() as u64);
            assert_eq!(snap.connections, 1);

            let _ = tx.send(true);
            let _ = srv_h.await;
        }
    }

    #[tokio::test]
    async fn blocked_hosts_reject_exact_and_subdomains_with_rep_not_allowed() {
        let mut cfg = PoolConfig::default();
        cfg.listen_port = 0;
        cfg.stats_port = 0;
        cfg.health_check_interval = 0.0;
        cfg.blocked_hosts = crate::config::normalize_blocked_hosts(vec![
            ".dl.google.com.".to_string(),
            "gvt1.com".to_string(),
        ]);
        cfg.upstreams.push(UpstreamSpec {
            host: "127.0.0.1".to_string(),
            port: 9,
            username: String::new(),
            password: String::new(),
            label: "unreachable".to_string(),
            priority: 0,
            scheme: "socks5".to_string(),
        });

        assert!(host_matches_blocked("dl.google.com", &cfg.blocked_hosts));
        assert!(host_matches_blocked("rr1.gvt1.com", &cfg.blocked_hosts));
        assert!(!host_matches_blocked("notgvt1.com", &cfg.blocked_hosts));
        assert!(!host_matches_blocked(
            "gvt1.com.evil.test",
            &cfg.blocked_hosts
        ));

        let server = ProxyPoolServer::bind(cfg).await.unwrap();
        let pool_addr = server.socks_local_addr().unwrap();
        let state = server.state();
        let (tx, rx) = watch::channel(false);
        let srv_h = tokio::spawn(async move {
            let _ = server.serve(rx).await;
        });

        assert_eq!(
            socks5_connect_domain_reply(pool_addr, "dl.google.com", 443).await,
            REP_NOT_ALLOWED
        );
        assert_eq!(
            socks5_connect_domain_reply(pool_addr, "rr4.gvt1.com", 443).await,
            REP_NOT_ALLOWED
        );
        let snap = state.traffic_snapshot();
        assert_eq!(snap.blocked_connections, 2);
        assert_eq!(snap.connections, 0);

        let _ = tx.send(true);
        let _ = srv_h.await;
    }

    #[tokio::test]
    async fn pinned_session_key_routes_strictly_to_target_upstream_without_cross_leak() {
        let (echo_addr, _echo_h) = spawn_echo_server().await;
        let (up1_addr, _u1_h) = spawn_socks5_proxy(Some(("acct1", "pass1"))).await;

        let mut cfg = PoolConfig {
            listen_port: 0,
            stats_port: 0,
            health_check_interval: 0.0,
            sticky_session_ttl: 3600.0,
            connect_timeout: 1.5,
            connect_retries: 1,
            ..Default::default()
        };
        // Slot 0 is dead; slot 1 is live. `pin-0` must NOT leak onto slot 1, while `pin-1` hits slot 1.
        cfg.upstreams.push(UpstreamSpec {
            host: "127.0.0.1".to_string(),
            port: 9,
            username: String::new(),
            password: String::new(),
            label: "dead-slot-0".to_string(),
            priority: 0,
            scheme: "socks5".to_string(),
        });
        cfg.upstreams.push(UpstreamSpec {
            host: up1_addr.ip().to_string(),
            port: up1_addr.port(),
            username: "acct1".to_string(),
            password: "pass1".to_string(),
            label: "live-slot-1".to_string(),
            priority: 0,
            scheme: "socks5".to_string(),
        });

        let server = ProxyPoolServer::bind(cfg).await.unwrap();
        let pool_addr = server.socks_local_addr().unwrap();
        let state = server.state();
        let (tx, rx) = watch::channel(false);
        let srv_h = tokio::spawn(async move {
            let _ = server.serve(rx).await;
        });

        let echoed =
            socks5_echo_via_pool(pool_addr, echo_addr, Some("pin-1"), b"slot-1-only").await;
        assert_eq!(echoed, b"slot-1-only");

        // `pin-0` must fail with REP_CONN_REFUSED instead of leaking onto live slot 1.
        let mut s = TcpStream::connect(pool_addr).await.unwrap();
        s.write_all(&[SOCKS5_VER, 0x01, AUTH_USERPASS])
            .await
            .unwrap();
        let mut g = [0u8; 2];
        s.read_exact(&mut g).await.unwrap();
        assert_eq!(g, [SOCKS5_VER, AUTH_USERPASS]);
        s.write_all(&[
            USERPASS_VER,
            5,
            b'p',
            b'i',
            b'n',
            b'-',
            b'0',
            6,
            b's',
            b't',
            b'i',
            b'c',
            b'k',
            b'y',
        ])
        .await
        .unwrap();
        let mut a = [0u8; 2];
        s.read_exact(&mut a).await.unwrap();
        assert_eq!(a, [USERPASS_VER, AUTH_SUCCESS]);
        let ip = match echo_addr.ip() {
            std::net::IpAddr::V4(v4) => v4.octets(),
            _ => unreachable!(),
        };
        let mut req = vec![SOCKS5_VER, CMD_CONNECT, 0x00, 0x01];
        req.extend_from_slice(&ip);
        req.extend_from_slice(&echo_addr.port().to_be_bytes());
        s.write_all(&req).await.unwrap();
        let mut rep = [0u8; 10];
        s.read_exact(&mut rep).await.unwrap();
        assert_eq!(rep[1], REP_CONN_REFUSED);

        let snap = state.stats_dto();
        assert_eq!(snap.upstreams[0].success_count, 0);
        assert_eq!(snap.upstreams[1].success_count, 1);

        let _ = tx.send(true);
        let _ = srv_h.await;
    }

    #[tokio::test]
    async fn dynamic_pinned_credentials_override_template_slot_without_changing_host() {
        let (echo_addr, _echo_h) = spawn_echo_server().await;
        // Upstream requires rotated credentials ("user-sid-rotated", "pw-sid-rotated"),
        // whereas pool slot 0 is configured with template ("user-sid-init", "pw-sid-init").
        let (up_addr, _up_h) =
            spawn_socks5_proxy(Some(("user-sid-rotated", "pw-sid-rotated"))).await;

        let cfg = PoolConfig {
            listen_port: 0,
            stats_port: 0,
            health_check_interval: 0.0,
            sticky_session_ttl: 3600.0,
            connect_timeout: 2.0,
            connect_retries: 0,
            upstreams: vec![UpstreamSpec {
                host: up_addr.ip().to_string(),
                port: up_addr.port(),
                username: "user-sid-init".to_string(),
                password: "pw-sid-init".to_string(),
                label: "template-slot-0".to_string(),
                priority: 0,
                scheme: "socks5".to_string(),
            }],
            ..Default::default()
        };

        let server = ProxyPoolServer::bind(cfg).await.unwrap();
        let pool_addr = server.socks_local_addr().unwrap();
        let (tx, rx) = watch::channel(false);
        let srv_h = tokio::spawn(async move {
            let _ = server.serve(rx).await;
        });

        let b64_u = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(b"user-sid-rotated");
        let b64_p = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(b"pw-sid-rotated");
        let uname = format!("pin-0.{b64_u}");
        let pwd = format!("p.{b64_p}");
        assert_eq!(
            parse_pinned_upstream(&uname, &pwd),
            Some(PinnedUpstream {
                idx: 0,
                username: Some("user-sid-rotated".to_string()),
                password: Some("pw-sid-rotated".to_string()),
            })
        );
        assert_eq!(parse_pinned_upstream("pin-0.%%%bad%%%", "sticky"), None);

        let mut s = TcpStream::connect(pool_addr).await.unwrap();
        s.write_all(&[SOCKS5_VER, 0x01, AUTH_USERPASS])
            .await
            .unwrap();
        let mut g = [0u8; 2];
        s.read_exact(&mut g).await.unwrap();
        assert_eq!(g, [SOCKS5_VER, AUTH_USERPASS]);
        let mut auth = vec![USERPASS_VER, uname.len() as u8];
        auth.extend_from_slice(uname.as_bytes());
        auth.push(pwd.len() as u8);
        auth.extend_from_slice(pwd.as_bytes());
        s.write_all(&auth).await.unwrap();
        let mut ar = [0u8; 2];
        s.read_exact(&mut ar).await.unwrap();
        assert_eq!(ar, [USERPASS_VER, AUTH_SUCCESS]);

        let ip = match echo_addr.ip() {
            std::net::IpAddr::V4(v4) => v4.octets(),
            _ => unreachable!(),
        };
        let mut req = vec![SOCKS5_VER, CMD_CONNECT, 0x00, 0x01];
        req.extend_from_slice(&ip);
        req.extend_from_slice(&echo_addr.port().to_be_bytes());
        s.write_all(&req).await.unwrap();
        let mut rep = [0u8; 10];
        s.read_exact(&mut rep).await.unwrap();
        assert_eq!(rep[1], REP_SUCCEEDED);

        s.write_all(b"rotated-sid-ok").await.unwrap();
        let mut out = vec![0u8; 14];
        s.read_exact(&mut out).await.unwrap();
        assert_eq!(&out, b"rotated-sid-ok");

        let _ = tx.send(true);
        let _ = srv_h.await;
    }
}
