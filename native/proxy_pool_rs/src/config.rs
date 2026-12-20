use serde::{Deserialize, Serialize};
use std::io::Read;

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct UpstreamSpec {
    pub host: String,
    pub port: u16,
    #[serde(default)]
    pub username: String,
    #[serde(default)]
    pub password: String,
    #[serde(default)]
    pub label: String,
    #[serde(default)]
    pub priority: i32,
    #[serde(default = "default_scheme")]
    pub scheme: String,
}

fn default_scheme() -> String {
    "socks5".to_string()
}

fn default_host() -> String {
    "127.0.0.1".to_string()
}

fn default_port() -> u16 {
    18080
}

fn default_stats_port() -> u16 {
    18081
}

fn default_health_interval() -> f64 {
    30.0
}

fn default_health_timeout() -> f64 {
    5.0
}

fn default_connect_timeout() -> f64 {
    10.0
}

fn default_health_target_host() -> String {
    "cloudflare.com".to_string()
}

fn default_health_target_port() -> u16 {
    443
}

fn default_fail_threshold() -> u32 {
    3
}

fn default_health_edge_host() -> String {
    "chatgpt.com".to_string()
}

fn default_health_edge_path() -> String {
    "/login".to_string()
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PoolConfig {
    #[serde(default = "default_host")]
    pub listen_host: String,
    #[serde(default = "default_port")]
    pub listen_port: u16,
    #[serde(default = "default_host")]
    pub stats_host: String,
    #[serde(default = "default_stats_port")]
    pub stats_port: u16,
    /// When `Some(true)`, bind the stats HTTP listener even when `stats_port == 0` (ephemeral port).
    #[serde(default)]
    pub enable_stats: Option<bool>,
    #[serde(default = "default_health_interval")]
    pub health_check_interval: f64,
    #[serde(default = "default_health_timeout")]
    pub health_check_timeout: f64,
    #[serde(default = "default_connect_timeout")]
    pub connect_timeout: f64,
    #[serde(default = "default_health_target_host")]
    pub health_check_target_host: String,
    #[serde(default = "default_health_target_port")]
    pub health_check_target_port: u16,
    #[serde(default = "default_fail_threshold")]
    pub health_check_fail_threshold: u32,
    #[serde(default)]
    pub sticky_session_ttl: f64,
    #[serde(default)]
    pub upstreams: Vec<UpstreamSpec>,
    /// Optional first-hop proxy relay chained before dialing each upstream.
    #[serde(default)]
    pub hop_proxy: Option<UpstreamSpec>,
    /// Domain/subdomain blocklist rejected with SOCKS5 REP_NOT_ALLOWED (0x02).
    #[serde(default)]
    pub blocked_hosts: Vec<String>,
    /// Bounded connect retries (0..=3) before returning failure on a single upstream.
    #[serde(default)]
    pub connect_retries: u32,
    /// Verify the ChatGPT edge with a real HTTPS request instead of a bare
    /// tunnel check (`--health-edge-probe`).
    #[serde(default)]
    pub health_edge_probe: bool,
    #[serde(default = "default_health_edge_host")]
    pub health_edge_target_host: String,
    #[serde(default = "default_health_edge_path")]
    pub health_edge_target_path: String,
    /// Emit `READY <socks_addr> <stats_addr_or_none>` on stdout once bound.
    #[serde(default)]
    pub print_ready: bool,
}

impl Default for PoolConfig {
    fn default() -> Self {
        Self {
            listen_host: default_host(),
            listen_port: default_port(),
            stats_host: default_host(),
            stats_port: default_stats_port(),
            enable_stats: None,
            health_check_interval: default_health_interval(),
            health_check_timeout: default_health_timeout(),
            connect_timeout: default_connect_timeout(),
            health_check_target_host: default_health_target_host(),
            health_check_target_port: default_health_target_port(),
            health_check_fail_threshold: default_fail_threshold(),
            sticky_session_ttl: 0.0,
            upstreams: Vec::new(),
            hop_proxy: None,
            blocked_hosts: Vec::new(),
            connect_retries: 0,
            health_edge_probe: false,
            health_edge_target_host: default_health_edge_host(),
            health_edge_target_path: default_health_edge_path(),
            print_ready: false,
        }
    }
}

impl PoolConfig {
    pub fn should_bind_stats(&self) -> bool {
        self.enable_stats.unwrap_or(self.stats_port > 0)
    }
}

/// Mask credentials in a URL-like label so passwords never reach logs or `/stats`.
pub fn redact_label(raw: &str) -> String {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return String::new();
    }
    if let Some((scheme, rest)) = trimmed.split_once("://") {
        if let Some((auth, host_part)) = rest.rsplit_once('@') {
            if let Some((user, _pass)) = auth.split_once(':') {
                let user_display = if user.is_empty() { "***" } else { user };
                return format!("{scheme}://{user_display}:***@{host_part}");
            }
            return format!("{scheme}://***@{host_part}");
        }
        return trimmed.to_string();
    }
    if let Some((auth, host_part)) = trimmed.rsplit_once('@') {
        if let Some((user, _pass)) = auth.split_once(':') {
            return format!("{user}:***@{host_part}");
        }
    }
    trimmed.to_string()
}

/// Normalize blocked-host rules (lowercase, strip leading/trailing dots, deduplicate).
pub fn normalize_blocked_hosts(hosts: Vec<String>) -> Vec<String> {
    let mut cleaned = Vec::with_capacity(hosts.len());
    for raw in hosts {
        let host = raw.trim().to_ascii_lowercase();
        let trimmed = host.trim_matches('.');
        if !trimmed.is_empty() && !cleaned.iter().any(|x| x == trimmed) {
            cleaned.push(trimmed.to_string());
        }
    }
    cleaned
}

/// Exact domain or subdomain-boundary match (never partial label prefix).
pub fn host_matches_blocked(host: &str, rules: &[String]) -> bool {
    let candidate = host.trim().to_ascii_lowercase();
    let candidate = candidate.trim_end_matches('.');
    if candidate.is_empty() || rules.is_empty() {
        return false;
    }
    rules.iter().any(|rule| {
        candidate == rule
            || (candidate.len() > rule.len()
                && candidate.ends_with(rule.as_str())
                && candidate.as_bytes()[candidate.len() - rule.len() - 1] == b'.')
    })
}

/// Parse a standalone proxy URL (`scheme://[user:pass@]host:port` or `host:port:user:pass`).
pub fn parse_upstream_url(raw: &str) -> Result<UpstreamSpec, String> {
    let text = raw.trim();
    if text.is_empty() {
        return Err("empty proxy URL".to_string());
    }
    let (scheme, rest) = if let Some((s, r)) = text.split_once("://") {
        (s.to_ascii_lowercase(), r)
    } else {
        ("socks5".to_string(), text)
    };
    if !matches!(scheme.as_str(), "socks5" | "socks5h" | "http") {
        return Err(format!("unsupported upstream scheme: {scheme}"));
    }

    let authority = rest.split('/').next().unwrap_or(rest);
    if !text.contains("://") && !authority.contains('@') && !authority.starts_with('[') {
        let parts: Vec<&str> = authority.split(':').collect();
        if parts.len() == 4 {
            let port: u16 = parts[1]
                .parse()
                .map_err(|_| format!("invalid port in {}", redact_label(text)))?;
            return Ok(UpstreamSpec {
                host: parts[0].to_string(),
                port,
                username: parts[2].to_string(),
                password: parts[3].to_string(),
                label: redact_label(&format!("{}@{}:{}", parts[2], parts[0], port)),
                priority: 0,
                scheme,
            });
        }
    }

    let (username, password, host_port) = if let Some((auth, hp)) = authority.rsplit_once('@') {
        if let Some((u, p)) = auth.split_once(':') {
            (u.to_string(), p.to_string(), hp)
        } else {
            (auth.to_string(), String::new(), hp)
        }
    } else {
        (String::new(), String::new(), authority)
    };

    let (host, port_str) = if let Some(stripped) = host_port.strip_prefix('[') {
        let (h, tail) = stripped
            .split_once(']')
            .ok_or_else(|| format!("unclosed IPv6 literal in {}", redact_label(text)))?;
        let p = tail
            .strip_prefix(':')
            .ok_or_else(|| format!("missing port in {}", redact_label(text)))?;
        (h.to_string(), p)
    } else {
        let (h, p) = host_port
            .rsplit_once(':')
            .ok_or_else(|| format!("missing port in {}", redact_label(text)))?;
        (h.to_string(), p)
    };

    let port: u16 = port_str
        .parse()
        .map_err(|_| format!("invalid port in {}", redact_label(text)))?;
    if host.is_empty() || port == 0 {
        return Err(format!("invalid host/port in {}", redact_label(text)));
    }

    Ok(UpstreamSpec {
        host,
        port,
        username,
        password,
        label: redact_label(text),
        priority: 0,
        scheme,
    })
}

fn normalize_upstream(u: &mut UpstreamSpec) {
    u.scheme = u.scheme.trim().to_ascii_lowercase();
    if u.scheme.is_empty() {
        u.scheme = "socks5".to_string();
    }
    if u.label.trim().is_empty() {
        u.label = format!("{}://{}:{}", u.scheme, u.host, u.port);
    }
    u.label = redact_label(&u.label);
}

pub fn parse_cli_args<I: IntoIterator<Item = String>>(args: I) -> Result<PoolConfig, String> {
    let mut iter = args.into_iter().skip(1);
    let mut cfg = PoolConfig::default();
    let mut read_stdin = false;
    let mut cli_print_ready = false;

    while let Some(arg) = iter.next() {
        match arg.as_str() {
            "--config-stdin" => read_stdin = true,
            "--print-ready" => {
                cli_print_ready = true;
                cfg.print_ready = true;
            }
            "--host" => cfg.listen_host = iter.next().ok_or("missing value for --host")?,
            "--port" => {
                cfg.listen_port = iter
                    .next()
                    .ok_or("missing value for --port")?
                    .parse()
                    .map_err(|_| "invalid --port")?;
            }
            "--stats-host" => {
                cfg.stats_host = iter.next().ok_or("missing value for --stats-host")?
            }
            "--stats-port" => {
                cfg.stats_port = iter
                    .next()
                    .ok_or("missing value for --stats-port")?
                    .parse()
                    .map_err(|_| "invalid --stats-port")?;
            }
            "--upstreams" => {
                let raw = iter.next().ok_or("missing value for --upstreams")?;
                for part in raw.split(',').map(str::trim).filter(|s| !s.is_empty()) {
                    cfg.upstreams.push(parse_upstream_url(part)?);
                }
            }
            "--hop-proxy" => {
                let raw = iter.next().ok_or("missing value for --hop-proxy")?;
                let trimmed = raw.trim();
                cfg.hop_proxy = if trimmed.is_empty() {
                    None
                } else {
                    Some(parse_upstream_url(trimmed)?)
                };
            }
            "--blocked-hosts" => {
                let raw = iter.next().ok_or("missing value for --blocked-hosts")?;
                for part in raw.split(',').map(str::trim).filter(|s| !s.is_empty()) {
                    cfg.blocked_hosts.push(part.to_string());
                }
            }
            "--connect-retries" => {
                cfg.connect_retries = iter
                    .next()
                    .ok_or("missing value for --connect-retries")?
                    .parse()
                    .map_err(|_| "invalid --connect-retries")?;
            }
            "--health-interval" => {
                cfg.health_check_interval = iter
                    .next()
                    .ok_or("missing value for --health-interval")?
                    .parse()
                    .map_err(|_| "invalid --health-interval")?;
            }
            "--health-timeout" => {
                cfg.health_check_timeout = iter
                    .next()
                    .ok_or("missing value for --health-timeout")?
                    .parse()
                    .map_err(|_| "invalid --health-timeout")?;
            }
            "--connect-timeout" => {
                cfg.connect_timeout = iter
                    .next()
                    .ok_or("missing value for --connect-timeout")?
                    .parse()
                    .map_err(|_| "invalid --connect-timeout")?;
            }
            "--sticky-session-ttl" => {
                cfg.sticky_session_ttl = iter
                    .next()
                    .ok_or("missing value for --sticky-session-ttl")?
                    .parse()
                    .map_err(|_| "invalid --sticky-session-ttl")?;
            }
            "--health-target-host" => {
                cfg.health_check_target_host = iter
                    .next()
                    .ok_or("missing value for --health-target-host")?;
            }
            "--health-target-port" => {
                cfg.health_check_target_port = iter
                    .next()
                    .ok_or("missing value for --health-target-port")?
                    .parse()
                    .map_err(|_| "invalid --health-target-port")?;
            }
            "--fail-threshold" => {
                cfg.health_check_fail_threshold = iter
                    .next()
                    .ok_or("missing value for --fail-threshold")?
                    .parse()
                    .map_err(|_| "invalid --fail-threshold")?;
            }
            "--help" | "-h" => {
                return Err(
                    "Usage: proxy-pool-rs [--config-stdin] [--print-ready] [--host H --port P --stats-host SH --stats-port SP --upstreams URL,... --hop-proxy URL --blocked-hosts H,...]"
                        .to_string(),
                );
            }
            other => return Err(format!("unknown argument: {other}")),
        }
    }

    if read_stdin {
        let mut buf = String::new();
        std::io::stdin()
            .read_to_string(&mut buf)
            .map_err(|e| format!("failed reading --config-stdin: {e}"))?;
        cfg =
            serde_json::from_str(&buf).map_err(|e| format!("invalid --config-stdin JSON: {e}"))?;
        if cli_print_ready {
            cfg.print_ready = true;
        }
    }

    if cfg.health_check_fail_threshold == 0 {
        cfg.health_check_fail_threshold = 1;
    }
    if cfg.sticky_session_ttl < 0.0 || !cfg.sticky_session_ttl.is_finite() {
        cfg.sticky_session_ttl = 0.0;
    }
    if cfg.stats_host.trim().is_empty() {
        cfg.stats_host = "127.0.0.1".to_string();
    }
    cfg.connect_retries = cfg.connect_retries.min(3);
    cfg.blocked_hosts = normalize_blocked_hosts(cfg.blocked_hosts);
    for u in &mut cfg.upstreams {
        normalize_upstream(u);
    }
    if let Some(hop) = cfg.hop_proxy.as_mut() {
        normalize_upstream(hop);
    }

    Ok(cfg)
}
