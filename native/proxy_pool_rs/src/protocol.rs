use base64::Engine;
use std::io;
use std::net::{Ipv4Addr, Ipv6Addr};
use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, ReadBuf};
use tokio::net::TcpStream;
use tokio::time::timeout;

use crate::config::UpstreamSpec;

pub const SOCKS5_VER: u8 = 0x05;
pub const AUTH_NO_AUTH: u8 = 0x00;
pub const AUTH_USERPASS: u8 = 0x02;
pub const AUTH_NO_ACCEPTABLE: u8 = 0xFF;

pub const USERPASS_VER: u8 = 0x01;
pub const AUTH_SUCCESS: u8 = 0x00;

pub const CMD_CONNECT: u8 = 0x01;
pub const ATYP_IPV4: u8 = 0x01;
pub const ATYP_DOMAIN: u8 = 0x03;
pub const ATYP_IPV6: u8 = 0x04;

pub const REP_SUCCEEDED: u8 = 0x00;
pub const REP_GENERAL_FAILURE: u8 = 0x01;
pub const REP_NOT_ALLOWED: u8 = 0x02;
pub const REP_CONN_REFUSED: u8 = 0x05;
pub const REP_CMD_NOT_SUPPORTED: u8 = 0x07;
pub const REP_ADDR_NOT_SUPPORTED: u8 = 0x08;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TargetAddr {
    Ipv4(Ipv4Addr),
    Domain(String),
    Ipv6(Ipv6Addr),
}

impl TargetAddr {
    pub fn from_host(host: &str) -> Self {
        let trimmed = host.trim().trim_start_matches('[').trim_end_matches(']');
        if let Ok(ip) = trimmed.parse::<Ipv4Addr>() {
            return TargetAddr::Ipv4(ip);
        }
        if let Ok(ip) = trimmed.parse::<Ipv6Addr>() {
            return TargetAddr::Ipv6(ip);
        }
        TargetAddr::Domain(trimmed.to_string())
    }

    pub fn host_string(&self) -> String {
        match self {
            TargetAddr::Ipv4(ip) => ip.to_string(),
            TargetAddr::Domain(d) => d.clone(),
            TargetAddr::Ipv6(ip) => ip.to_string(),
        }
    }

    pub fn http_authority(&self, port: u16) -> String {
        match self {
            TargetAddr::Ipv6(ip) => format!("[{ip}]:{port}"),
            other => format!("{}:{port}", other.host_string()),
        }
    }
}

/// A dialled upstream connection: plain TCP or TLS (for `https://` proxies).
///
/// TLS is recursive because the engine can wrap twice: a `https://` hop proxy
/// is TLS to the hop, then the tunnel to a `https://` upstream is TLS again.
pub enum UpstreamStream {
    Plain(TcpStream),
    Tls(Box<tokio_native_tls::TlsStream<UpstreamStream>>),
}

impl AsyncRead for UpstreamStream {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &mut ReadBuf<'_>,
    ) -> Poll<io::Result<()>> {
        match &mut *self {
            UpstreamStream::Plain(stream) => Pin::new(stream).poll_read(cx, buf),
            UpstreamStream::Tls(stream) => Pin::new(stream.as_mut()).poll_read(cx, buf),
        }
    }
}

impl AsyncWrite for UpstreamStream {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        match &mut *self {
            UpstreamStream::Plain(stream) => Pin::new(stream).poll_write(cx, buf),
            UpstreamStream::Tls(stream) => Pin::new(stream.as_mut()).poll_write(cx, buf),
        }
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        match &mut *self {
            UpstreamStream::Plain(stream) => Pin::new(stream).poll_flush(cx),
            UpstreamStream::Tls(stream) => Pin::new(stream.as_mut()).poll_flush(cx),
        }
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        match &mut *self {
            UpstreamStream::Plain(stream) => Pin::new(stream).poll_shutdown(cx),
            UpstreamStream::Tls(stream) => Pin::new(stream.as_mut()).poll_shutdown(cx),
        }
    }
}

async fn wrap_tls(stream: UpstreamStream, domain: &str) -> io::Result<UpstreamStream> {
    let connector = native_tls::TlsConnector::builder()
        .build()
        .map_err(|e| io::Error::new(io::ErrorKind::Other, format!("tls connector: {e}")))?;
    let connector = tokio_native_tls::TlsConnector::from(connector);
    let tls = connector
        .connect(domain, stream)
        .await
        .map_err(|e| {
            io::Error::new(
                io::ErrorKind::Other,
                format!("upstream TLS handshake failed: {e}"),
            )
        })?;
    Ok(UpstreamStream::Tls(Box::new(tls)))
}

pub fn build_socks5_reply(reply: u8) -> [u8; 10] {
    [SOCKS5_VER, reply, 0x00, ATYP_IPV4, 0, 0, 0, 0, 0, 0]
}

pub async fn read_socks5_target<R: AsyncRead + Unpin>(
    reader: &mut R,
    atyp: u8,
) -> io::Result<(TargetAddr, u16)> {
    let target = match atyp {
        ATYP_IPV4 => {
            let mut raw = [0u8; 4];
            reader.read_exact(&mut raw).await?;
            TargetAddr::Ipv4(Ipv4Addr::from(raw))
        }
        ATYP_DOMAIN => {
            let mut len_buf = [0u8; 1];
            reader.read_exact(&mut len_buf).await?;
            let mut domain = vec![0u8; len_buf[0] as usize];
            reader.read_exact(&mut domain).await?;
            TargetAddr::Domain(String::from_utf8_lossy(&domain).into_owned())
        }
        ATYP_IPV6 => {
            let mut raw = [0u8; 16];
            reader.read_exact(&mut raw).await?;
            TargetAddr::Ipv6(Ipv6Addr::from(raw))
        }
        _ => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("unsupported ATYP: {atyp:#x}"),
            ));
        }
    };
    let mut port_buf = [0u8; 2];
    reader.read_exact(&mut port_buf).await?;
    Ok((target, u16::from_be_bytes(port_buf)))
}

pub async fn read_userpass_credentials<R: AsyncRead + Unpin>(
    reader: &mut R,
    step_timeout: Duration,
) -> Option<(String, String)> {
    let fut = async {
        let mut hdr = [0u8; 2];
        reader.read_exact(&mut hdr).await.ok()?;
        if hdr[0] != USERPASS_VER {
            return None;
        }
        let ulen = hdr[1] as usize;
        let mut uname = vec![0u8; ulen];
        if ulen > 0 {
            reader.read_exact(&mut uname).await.ok()?;
        }
        let mut plen_buf = [0u8; 1];
        reader.read_exact(&mut plen_buf).await.ok()?;
        let plen = plen_buf[0] as usize;
        let mut pwd = vec![0u8; plen];
        if plen > 0 {
            reader.read_exact(&mut pwd).await.ok()?;
        }
        Some((
            String::from_utf8_lossy(&uname).trim().to_string(),
            String::from_utf8_lossy(&pwd).trim().to_string(),
        ))
    };
    timeout(step_timeout, fut).await.ok().flatten()
}

pub async fn read_userpass_session_key<R: AsyncRead + Unpin>(
    reader: &mut R,
    step_timeout: Duration,
) -> Option<String> {
    read_userpass_credentials(reader, step_timeout)
        .await
        .map(|(u, _)| u)
}

pub async fn socks5_upstream_handshake<S: AsyncRead + AsyncWrite + Unpin>(
    stream: &mut S,
    upstream: &UpstreamSpec,
    target: &TargetAddr,
    dest_port: u16,
    step_timeout: Duration,
) -> io::Result<()> {
    let fut = async {
        if !upstream.username.is_empty() && !upstream.password.is_empty() {
            stream
                .write_all(&[SOCKS5_VER, 0x02, AUTH_NO_AUTH, AUTH_USERPASS])
                .await?;
        } else {
            stream.write_all(&[SOCKS5_VER, 0x01, AUTH_NO_AUTH]).await?;
        }
        stream.flush().await?;

        let mut resp = [0u8; 2];
        stream.read_exact(&mut resp).await?;
        match resp[1] {
            AUTH_NO_AUTH => {}
            AUTH_USERPASS => {
                let u = upstream.username.as_bytes();
                let p = upstream.password.as_bytes();
                if u.len() > 255 || p.len() > 255 {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "upstream credentials exceed 255 bytes",
                    ));
                }
                let mut auth = Vec::with_capacity(3 + u.len() + p.len());
                auth.push(USERPASS_VER);
                auth.push(u.len() as u8);
                auth.extend_from_slice(u);
                auth.push(p.len() as u8);
                auth.extend_from_slice(p);
                stream.write_all(&auth).await?;
                stream.flush().await?;

                let mut auth_resp = [0u8; 2];
                stream.read_exact(&mut auth_resp).await?;
                if auth_resp[1] != AUTH_SUCCESS {
                    return Err(io::Error::new(
                        io::ErrorKind::PermissionDenied,
                        "upstream auth failed",
                    ));
                }
            }
            AUTH_NO_ACCEPTABLE => {
                return Err(io::Error::new(
                    io::ErrorKind::PermissionDenied,
                    "upstream: no acceptable auth method",
                ));
            }
            other => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("upstream returned unexpected auth method {other:#x}"),
                ));
            }
        }

        let mut req = Vec::with_capacity(64);
        req.extend_from_slice(&[SOCKS5_VER, CMD_CONNECT, 0x00]);
        match target {
            TargetAddr::Ipv4(ip) => {
                req.push(ATYP_IPV4);
                req.extend_from_slice(&ip.octets());
            }
            TargetAddr::Domain(domain) => {
                let bytes = domain.as_bytes();
                if bytes.len() > 255 {
                    return Err(io::Error::new(
                        io::ErrorKind::InvalidInput,
                        "domain exceeds 255 bytes",
                    ));
                }
                req.push(ATYP_DOMAIN);
                req.push(bytes.len() as u8);
                req.extend_from_slice(bytes);
            }
            TargetAddr::Ipv6(ip) => {
                req.push(ATYP_IPV6);
                req.extend_from_slice(&ip.octets());
            }
        }
        req.extend_from_slice(&dest_port.to_be_bytes());
        stream.write_all(&req).await?;
        stream.flush().await?;

        let mut reply = [0u8; 4];
        stream.read_exact(&mut reply).await?;
        if reply[1] != REP_SUCCEEDED {
            return Err(io::Error::new(
                io::ErrorKind::ConnectionRefused,
                format!("upstream CONNECT reply: {:#x}", reply[1]),
            ));
        }

        match reply[3] {
            ATYP_IPV4 => {
                let mut skip = [0u8; 6];
                stream.read_exact(&mut skip).await?;
            }
            ATYP_DOMAIN => {
                let mut ln = [0u8; 1];
                stream.read_exact(&mut ln).await?;
                let mut skip = vec![0u8; ln[0] as usize + 2];
                stream.read_exact(&mut skip).await?;
            }
            ATYP_IPV6 => {
                let mut skip = [0u8; 18];
                stream.read_exact(&mut skip).await?;
            }
            other => {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("upstream returned unsupported bind ATYP {other:#x}"),
                ));
            }
        }
        Ok(())
    };

    timeout(step_timeout, fut)
        .await
        .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "upstream SOCKS5 handshake timeout"))?
}

/// Read one `\n`-terminated HTTP header line without buffering past the newline.
async fn read_http_line_unbuffered<R: AsyncRead + Unpin>(
    stream: &mut R,
    max_len: usize,
) -> io::Result<String> {
    let mut buf = Vec::with_capacity(128);
    let mut byte = [0u8; 1];
    while buf.len() < max_len {
        let n = stream.read(&mut byte).await?;
        if n == 0 {
            break;
        }
        buf.push(byte[0]);
        if byte[0] == b'\n' {
            break;
        }
    }
    Ok(String::from_utf8_lossy(&buf).into_owned())
}

pub async fn http_connect_upstream_handshake<S: AsyncRead + AsyncWrite + Unpin>(
    stream: &mut S,
    upstream: &UpstreamSpec,
    target: &TargetAddr,
    dest_port: u16,
    step_timeout: Duration,
) -> io::Result<()> {
    let fut = async {
        let authority = target.http_authority(dest_port);
        let mut req = format!("CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\n");
        if !upstream.username.is_empty() {
            let creds = format!("{}:{}", upstream.username, upstream.password);
            let token = base64::engine::general_purpose::STANDARD.encode(creds.as_bytes());
            req.push_str(&format!("Proxy-Authorization: Basic {token}\r\n"));
        }
        req.push_str("Proxy-Connection: keep-alive\r\n\r\n");
        stream.write_all(req.as_bytes()).await?;
        stream.flush().await?;

        let status_line = read_http_line_unbuffered(stream, 4096).await?;
        if status_line.is_empty() {
            return Err(io::Error::new(
                io::ErrorKind::UnexpectedEof,
                "upstream closed during CONNECT",
            ));
        }
        let code: u16 = status_line
            .split_whitespace()
            .nth(1)
            .and_then(|s| s.parse().ok())
            .ok_or_else(|| {
                io::Error::new(
                    io::ErrorKind::InvalidData,
                    format!("unparsable CONNECT status: {}", status_line.trim()),
                )
            })?;

        for _ in 0..128 {
            let line = read_http_line_unbuffered(stream, 8192).await?;
            if line.is_empty() || line == "\r\n" || line == "\n" {
                break;
            }
        }

        if !(200..300).contains(&code) {
            return Err(io::Error::new(
                io::ErrorKind::ConnectionRefused,
                format!("upstream CONNECT reply: HTTP {code}"),
            ));
        }
        Ok(())
    };

    timeout(step_timeout, fut)
        .await
        .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "upstream HTTP CONNECT timeout"))?
}

pub async fn tunnel_on_stream<S: AsyncRead + AsyncWrite + Unpin>(
    stream: &mut S,
    upstream: &UpstreamSpec,
    target: &TargetAddr,
    dest_port: u16,
    connect_timeout: Duration,
) -> io::Result<()> {
    match upstream.scheme.as_str() {
        "http" | "https" => {
            http_connect_upstream_handshake(stream, upstream, target, dest_port, connect_timeout)
                .await
        }
        "socks5" | "socks5h" => {
            socks5_upstream_handshake(stream, upstream, target, dest_port, connect_timeout).await
        }
        other => Err(io::Error::new(
            io::ErrorKind::Unsupported,
            format!("unsupported upstream scheme in rust engine: {other}"),
        )),
    }
}

pub async fn connect_through_upstream(
    upstream: &UpstreamSpec,
    target: &TargetAddr,
    dest_port: u16,
    connect_timeout: Duration,
) -> io::Result<UpstreamStream> {
    connect_through_chain(None, upstream, target, dest_port, connect_timeout).await
}

/// Dial `target:dest_port` directly through `upstream`, or chained through `hop -> upstream`.
///
/// A `https://` upstream (or hop) wraps the connection to that proxy in TLS
/// before its CONNECT handshake, matching the Python engine's
/// ``asyncio.open_connection(..., ssl=upstream.scheme == "https")``.
pub async fn connect_through_chain(
    hop: Option<&UpstreamSpec>,
    upstream: &UpstreamSpec,
    target: &TargetAddr,
    dest_port: u16,
    connect_timeout: Duration,
) -> io::Result<UpstreamStream> {
    let first = hop.unwrap_or(upstream);
    let tcp = timeout(
        connect_timeout,
        TcpStream::connect((first.host.as_str(), first.port)),
    )
    .await
    .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "upstream TCP connect timeout"))??;
    let _ = tcp.set_nodelay(true);
    let mut stream = UpstreamStream::Plain(tcp);
    if first.scheme.eq_ignore_ascii_case("https") {
        stream = wrap_tls(stream, &first.host).await?;
    }

    if let Some(hop_spec) = hop {
        let up_target = TargetAddr::from_host(&upstream.host);
        tunnel_on_stream(
            &mut stream,
            hop_spec,
            &up_target,
            upstream.port,
            connect_timeout,
        )
        .await?;
        if upstream.scheme.eq_ignore_ascii_case("https") {
            stream = wrap_tls(stream, &upstream.host).await?;
        }
    }
    tunnel_on_stream(&mut stream, upstream, target, dest_port, connect_timeout).await?;
    Ok(stream)
}

/// Format a Unix timestamp in seconds (fractional) as UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SS.ffffff+00:00`).
pub fn format_utc_iso8601(ts: SystemTime) -> String {
    let dur = ts.duration_since(UNIX_EPOCH).unwrap_or_default();
    let total_secs = dur.as_secs() as i64;
    let micros = dur.subsec_micros();
    let days = total_secs.div_euclid(86_400);
    let secs_of_day = total_secs.rem_euclid(86_400);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;

    // Howard Hinnant civil-from-days algorithm (Gregorian calendar).
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let mut y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    if m <= 2 {
        y += 1;
    }
    format!("{y:04}-{m:02}-{d:02}T{hour:02}:{minute:02}:{second:02}.{micros:06}+00:00")
}


// ── edge health probe (--health-edge-probe) ─────────────────────────────────
//
// Mirrors ``sms_tool/proxy/edge_probe.py::probe_openai_edge`` + the kernel's
// ``classify_edge_response``: tunnel to the ChatGPT edge, TLS, one anonymous
// ``GET /login`` and classify the reply. Only ``clean`` counts as healthy.

pub const EDGE_BODY_LIMIT: usize = 65536;
pub const EDGE_CLEAN: &str = "clean";
pub const EDGE_BLOCKED: &str = "blocked";
pub const EDGE_DEGRADED: &str = "degraded";
pub const EDGE_DEAD: &str = "dead";

/// Pinned to ``sms_tool/kernel/error_classification.py::_CHALLENGE_MARKERS``.
pub const EDGE_CHALLENGE_MARKERS: [&str; 7] = [
    "cf-chl",
    "cf_chl",
    "cf-mitigated",
    "challenge-platform",
    "just a moment",
    "attention required",
    "enable javascript and cookies to continue",
];

pub fn classify_edge_response(status_code: u16, body: &str, headers: &str) -> &'static str {
    if status_code == 0 {
        return EDGE_DEAD;
    }
    let text: String = body.chars().take(EDGE_BODY_LIMIT).collect::<String>().to_lowercase();
    let headers_lower = headers.to_lowercase();
    let challenge = EDGE_CHALLENGE_MARKERS
        .iter()
        .any(|marker| text.contains(marker) || headers_lower.contains(marker));
    if status_code == 403 {
        return EDGE_BLOCKED;
    }
    if challenge && status_code >= 400 {
        return EDGE_BLOCKED;
    }
    if (200..400).contains(&status_code) {
        return EDGE_CLEAN;
    }
    if status_code == 401 || status_code == 429 {
        return EDGE_CLEAN;
    }
    EDGE_DEGRADED
}

pub struct EdgeProbeOutcome {
    pub ok: bool,
    pub detail: String,
}

async fn read_http_response(stream: &mut UpstreamStream) -> io::Result<(u16, String, String)> {
    let mut raw: Vec<u8> = Vec::with_capacity(4096);
    let mut buf = [0u8; 2048];
    // Read until the header terminator (or a bounded 64 KB).
    while raw.len() < EDGE_BODY_LIMIT {
        let n = stream.read(&mut buf).await?;
        if n == 0 {
            break;
        }
        raw.extend_from_slice(&buf[..n]);
        if let Some(pos) = raw.windows(4).position(|w| w == b"\r\n\r\n") {
            let head = String::from_utf8_lossy(&raw[..pos]).into_owned();
            let mut lines = head.lines();
            let status_line = lines.next().unwrap_or("");
            let status_code = status_line
                .split_whitespace()
                .nth(1)
                .and_then(|s| s.parse::<u16>().ok())
                .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidData, "unparsable edge status"))?;
            let headers = head.to_lowercase();
            let mut body = String::from_utf8_lossy(&raw[pos + 4..]).into_owned();
            let mut remaining = EDGE_BODY_LIMIT.saturating_sub(raw.len());
            while remaining > 0 && body.len() < EDGE_BODY_LIMIT {
                let want = remaining.min(buf.len());
                let n = stream.read(&mut buf[..want]).await.unwrap_or(0);
                if n == 0 {
                    break;
                }
                body.push_str(&String::from_utf8_lossy(&buf[..n]));
                remaining = remaining.saturating_sub(n);
            }
            if body.len() > EDGE_BODY_LIMIT {
                body.truncate(EDGE_BODY_LIMIT);
            }
            return Ok((status_code, body, headers));
        }
    }
    Err(io::Error::new(
        io::ErrorKind::UnexpectedEof,
        "edge response ended before headers",
    ))
}

/// Probe the ChatGPT edge through one upstream; returns ``(healthy, detail)``.
pub async fn probe_edge_through_upstream(
    hop: Option<&UpstreamSpec>,
    upstream: &UpstreamSpec,
    host: &str,
    port: u16,
    path: &str,
    timeout_budget: Duration,
) -> EdgeProbeOutcome {
    let fut = async {
        let target = TargetAddr::from_host(host);
        let mut stream = connect_through_chain(hop, upstream, &target, port, timeout_budget).await?;
        stream = wrap_tls(stream, host).await?;
        let request = format!(
            "GET {path} HTTP/1.1\r\nHost: {host}\r\nAccept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8\r\nAccept-Language: en-US,en;q=0.9\r\nConnection: close\r\n\r\n"
        );
        stream.write_all(request.as_bytes()).await?;
        stream.flush().await?;
        read_http_response(&mut stream).await
    };
    match timeout(timeout_budget, fut).await {
        Ok(Ok((status_code, body, headers))) => {
            let status = classify_edge_response(status_code, &body, &headers);
            if status == EDGE_CLEAN {
                EdgeProbeOutcome {
                    ok: true,
                    detail: String::new(),
                }
            } else {
                let mut detail = format!("edge:{status}:http_{status_code}");
                if status == EDGE_BLOCKED {
                    detail.push_str(":cloudflare");
                }
                EdgeProbeOutcome {
                    ok: false,
                    detail,
                }
            }
        }
        Ok(Err(exc)) => EdgeProbeOutcome {
            ok: false,
            detail: format!("edge:dead:{exc}"),
        },
        Err(_) => EdgeProbeOutcome {
            ok: false,
            detail: "edge:dead:timeout".to_string(),
        },
    }
}

#[cfg(test)]
mod edge_probe_tests {
    use super::*;

    #[test]
    fn classify_edge_response_matches_kernel_vocabulary() {
        assert_eq!(classify_edge_response(200, "ok", ""), EDGE_CLEAN);
        assert_eq!(classify_edge_response(302, "", ""), EDGE_CLEAN);
        assert_eq!(classify_edge_response(403, "", ""), EDGE_BLOCKED);
        assert_eq!(classify_edge_response(503, "just a moment", ""), EDGE_BLOCKED);
        assert_eq!(classify_edge_response(429, "rate limited", ""), EDGE_CLEAN);
        assert_eq!(classify_edge_response(502, "bad gateway", ""), EDGE_DEGRADED);
        assert_eq!(classify_edge_response(200, "cf-chl", ""), EDGE_CLEAN);
        assert_eq!(classify_edge_response(0, "", ""), EDGE_DEAD);
    }
}
