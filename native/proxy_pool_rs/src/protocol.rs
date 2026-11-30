use base64::Engine;
use std::io;
use std::net::{Ipv4Addr, Ipv6Addr};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tokio::io::{AsyncBufReadExt, AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt, BufReader};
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
pub const REP_CMD_NOT_SUPPORTED: u8 = 0x07;
pub const REP_ADDR_NOT_SUPPORTED: u8 = 0x08;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TargetAddr {
    Ipv4(Ipv4Addr),
    Domain(String),
    Ipv6(Ipv6Addr),
}

impl TargetAddr {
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

pub async fn read_userpass_session_key<R: AsyncRead + Unpin>(
    reader: &mut R,
    step_timeout: Duration,
) -> Option<String> {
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
        if plen > 0 {
            let mut pwd = vec![0u8; plen];
            reader.read_exact(&mut pwd).await.ok()?;
        }
        Some(String::from_utf8_lossy(&uname).trim().to_string())
    };
    timeout(step_timeout, fut).await.ok().flatten()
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

pub async fn http_connect_upstream_handshake(
    stream: &mut TcpStream,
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
        req.push_str("\r\n");
        stream.write_all(req.as_bytes()).await?;
        stream.flush().await?;

        let mut reader = BufReader::new(stream);
        let mut status_line = String::new();
        let n = reader.read_line(&mut status_line).await?;
        if n == 0 {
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

        let mut line = String::new();
        loop {
            line.clear();
            let read_n = reader.read_line(&mut line).await?;
            if read_n == 0 || line == "\r\n" || line == "\n" {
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

pub async fn connect_through_upstream(
    upstream: &UpstreamSpec,
    target: &TargetAddr,
    dest_port: u16,
    connect_timeout: Duration,
) -> io::Result<TcpStream> {
    let mut stream = timeout(
        connect_timeout,
        TcpStream::connect((upstream.host.as_str(), upstream.port)),
    )
    .await
    .map_err(|_| io::Error::new(io::ErrorKind::TimedOut, "upstream TCP connect timeout"))??;
    let _ = stream.set_nodelay(true);

    match upstream.scheme.as_str() {
        "http" => {
            http_connect_upstream_handshake(&mut stream, upstream, target, dest_port, connect_timeout)
                .await?;
        }
        "socks5" | "socks5h" => {
            socks5_upstream_handshake(&mut stream, upstream, target, dest_port, connect_timeout)
                .await?;
        }
        other => {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                format!("unsupported upstream scheme in rust engine: {other}"),
            ));
        }
    }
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
