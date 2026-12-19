//! Shared proxy URL parsing, normalization, URL splitting, and Playwright proxy helpers.
//!
//! Single Rust authority shared across `sms-kernel-rs`, `sms-accounts-rs`,
//! `sms-payment-rs`, and `sms-registration-rs`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

use crate::pytext::{percent_decode, percent_encode, py_str_or_empty, py_str_repr, py_trim};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedProxy {
    pub scheme: &'static str,
    pub host: String,
    pub port: u16,
    pub username: String,
    pub password: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SplitUrl {
    pub scheme: String,
    pub has_auth: bool,
    pub username: String,
    pub password: String,
    pub netloc: String,
    pub hostname: String,
    pub port: Option<u16>,
    pub path: String,
    pub query: String,
    pub fragment: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SplitParts {
    pub scheme: String,
    pub username: String,
    pub password: String,
    pub hostname: String,
    pub raw_port: Option<String>,
}

pub fn normalize_scheme(scheme: &str) -> Option<&'static str> {
    match py_trim(scheme).to_ascii_lowercase().as_str() {
        "socks" | "socks5" => Some("socks5"),
        "socks4" => Some("socks4"),
        "socks4a" => Some("socks4a"),
        "socks5h" => Some("socks5h"),
        "http" => Some("http"),
        "https" => Some("https"),
        _ => None,
    }
}

#[inline]
pub fn is_socks(scheme: &str) -> bool {
    matches!(scheme, "socks4" | "socks4a" | "socks5" | "socks5h")
}

pub fn parse_port(raw: &str) -> Option<u16> {
    let s = py_trim(raw);
    if s.is_empty() {
        return None;
    }
    let s = s.strip_prefix('+').unwrap_or(s);
    if s.is_empty() || !s.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    let n: u32 = s.parse().ok()?;
    (1..=65535).contains(&n).then_some(n as u16)
}

#[inline]
pub fn resolve_port(port: Option<u16>, scheme: &str) -> Option<u16> {
    port.or_else(|| is_socks(scheme).then_some(1080))
}

pub fn normalize_host(host: &str) -> Option<String> {
    let mut h = py_trim(host);
    if h.is_empty() {
        return None;
    }
    if let Some(inner) = h.strip_prefix('[').and_then(|s| s.strip_suffix(']')) {
        h = inner;
    }
    Some(h.to_string())
}

pub fn split_host_port(raw: &str) -> (String, Option<u16>) {
    let hp = py_trim(raw);
    if let Some(after_open) = hp.strip_prefix('[') {
        let Some(end) = after_open.find(']') else {
            return (String::new(), None);
        };
        let host = &after_open[..end];
        let tail = &after_open[end + 1..];
        if let Some(port_s) = tail.strip_prefix(':') {
            return (host.to_string(), parse_port(port_s));
        }
        return (host.to_string(), None);
    }
    let colons = hp.bytes().filter(|&b| b == b':').count();
    if colons > 1 {
        return (String::new(), None);
    }
    if let Some((h, p)) = hp.rsplit_once(':') {
        return (h.to_string(), parse_port(p));
    }
    (hp.to_string(), None)
}

/// Split a proxy pool string on commas / newlines, trimming each non-empty item.
pub fn split_pool_text(raw: &str) -> Vec<String> {
    let mut out = Vec::new();
    for line in raw.split(['\r', '\n']) {
        for part in line.split(',') {
            let trimmed = py_trim(part);
            if !trimmed.is_empty() {
                out.push(trimmed.to_string());
            }
        }
    }
    out
}

/// Mirror the ValueError raised by `parse_proxy`'s bracketed IPv6 branch when
/// the `]:` tail has no credential colon (`"...[::1]:8a80"`).
pub fn parse_proxy_checked(raw: &str, default_scheme: &str) -> Result<Option<ParsedProxy>, String> {
    let trimmed = py_trim(raw);
    if !trimmed.is_empty() {
        let owned_val;
        let value = if trimmed.contains('：') {
            owned_val = trimmed.replace('：', ":");
            owned_val.as_str()
        } else {
            trimmed
        };
        let rest = match value.split_once("://") {
            Some((_, after)) => after,
            None => value,
        };
        if let Some(after_open) = rest.strip_prefix('[') {
            let parts = rest.split(':').count();
            let (_, port) = split_host_port(rest);
            if port.is_none()
                && parts > 2
                && after_open
                    .split_once("]:")
                    .is_some_and(|(_, tail)| !tail.contains(':'))
            {
                return Err(
                    "ValueError: not enough values to unpack (expected 2, got 1)".to_string(),
                );
            }
        }
    }
    Ok(parse_proxy_internal(raw, default_scheme))
}

pub fn parse_proxy_internal(raw: &str, default_scheme: &str) -> Option<ParsedProxy> {
    let trimmed = py_trim(raw);
    if trimmed.is_empty() {
        return None;
    }
    let owned_val;
    let value = if trimmed.contains('：') {
        owned_val = trimmed.replace('：', ":");
        owned_val.as_str()
    } else {
        trimmed
    };

    let default = normalize_scheme(default_scheme).unwrap_or("http");
    let (scheme, rest) = if let Some((scheme_raw, after)) = value.split_once("://") {
        (normalize_scheme(scheme_raw)?, after)
    } else {
        (default, value)
    };

    if let Some((userinfo, hostport)) = rest.rsplit_once('@') {
        let (u, p) = userinfo.split_once(':').unwrap_or((userinfo, ""));
        let (h_raw, port) = split_host_port(hostport);
        let host = normalize_host(&h_raw)?;
        let port = resolve_port(port, scheme)?;
        return Some(ParsedProxy {
            scheme,
            host,
            port,
            username: percent_decode(u),
            password: percent_decode(p),
        });
    }

    let parts: Vec<&str> = rest.split(':').collect();
    if parts.len() == 4
        && let Some(port) = parse_port(parts[1])
    {
        let host = normalize_host(parts[0])?;
        return Some(ParsedProxy {
            scheme,
            host,
            port,
            username: percent_decode(parts[2]),
            password: percent_decode(parts[3]),
        });
    }

    if let Some(after_open) = rest.strip_prefix('[') {
        let (h_raw, port) = split_host_port(rest);
        let host = normalize_host(&h_raw)?;
        if port.is_none()
            && parts.len() > 2
            && let Some((_, tail)) = after_open.split_once("]:")
            && let Some((port_s, creds)) = tail.split_once(':')
            && let Some(p_num) = parse_port(port_s)
        {
            let (u, p) = creds.split_once(':').unwrap_or((creds, ""));
            return Some(ParsedProxy {
                scheme,
                host,
                port: p_num,
                username: percent_decode(u),
                password: percent_decode(p),
            });
        }
        let port = resolve_port(port, scheme)?;
        return Some(ParsedProxy {
            scheme,
            host,
            port,
            username: String::new(),
            password: String::new(),
        });
    }

    let (h_raw, port) = split_host_port(rest);
    let host = normalize_host(&h_raw)?;
    let port = resolve_port(port, scheme)?;
    Some(ParsedProxy {
        scheme,
        host,
        port,
        username: String::new(),
        password: String::new(),
    })
}

pub fn proxy_to_url_internal(entry: &ParsedProxy) -> String {
    let mut netloc =
        String::with_capacity(entry.host.len() + entry.username.len() + entry.password.len() + 16);
    if !entry.username.is_empty() {
        netloc.push_str(&percent_encode(&entry.username));
        if !entry.password.is_empty() {
            netloc.push(':');
            netloc.push_str(&percent_encode(&entry.password));
        }
        netloc.push('@');
    }
    if entry.host.contains(':') && !entry.host.starts_with('[') {
        netloc.push('[');
        netloc.push_str(&entry.host);
        netloc.push(']');
    } else {
        netloc.push_str(&entry.host);
    }
    if entry.port != 0 {
        netloc.push(':');
        netloc.push_str(&entry.port.to_string());
    }
    format!("{}://{netloc}", entry.scheme)
}

/// Normalize a single proxy string (permissive fallback matching `phone_proxy.normalize_proxy_url`).
pub fn normalize_proxy_str(raw: &str, default_scheme: &str) -> String {
    let value = py_trim(raw);
    if value.is_empty() {
        return String::new();
    }
    if let Some(entry) = parse_proxy_internal(value, default_scheme) {
        return proxy_to_url_internal(&entry);
    }
    let (scheme, rest) = value.split_once("://").unwrap_or(("", value));
    let parts: Vec<&str> = rest.split(':').collect();
    if !rest.contains('@')
        && parts.len() == 4
        && parts[0].contains('.')
        && !parts[1].is_empty()
        && parts[1].chars().all(|c| c.is_ascii_digit())
    {
        let sch = if scheme.is_empty() {
            default_scheme
        } else {
            scheme
        };
        return format!(
            "{sch}://{}:{}@{}:{}",
            percent_encode(parts[2]),
            percent_encode(parts[3]),
            parts[0],
            parts[1]
        );
    }
    if scheme.is_empty() {
        return format!("{default_scheme}://{rest}");
    }
    value.to_string()
}

/// Normalize a proxy or proxy-pool string, returning the first valid canonical URL (or `""`).
/// Mirrors `sms_tool.proxy.entry.normalize_proxy_url`.
pub fn normalize_proxy_url_first(raw: &str, default_scheme: &str) -> String {
    let value = py_trim(raw);
    if value.is_empty() {
        return String::new();
    }
    for part in split_pool_text(value) {
        if let Some(entry) = parse_proxy_internal(&part, default_scheme) {
            return proxy_to_url_internal(&entry);
        }
    }
    String::new()
}

/// Subset of `urllib.parse.urlsplit` matching Python's authority/hostname/port parsing.
pub fn py_urlsplit(url: &str) -> Option<SplitUrl> {
    let trimmed = url.trim_start_matches(|c: char| (c as u32) <= 0x20);
    let cleaned: String = trimmed
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let s = cleaned.as_str();
    let (scheme, rest) = if let Some(idx) = s.find(':') {
        let cand = &s[..idx];
        let valid_scheme = !cand.is_empty()
            && cand.as_bytes()[0].is_ascii_alphabetic()
            && cand
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'));
        if valid_scheme {
            (cand.to_ascii_lowercase(), &s[idx + 1..])
        } else {
            (String::new(), s)
        }
    } else {
        (String::new(), s)
    };
    let (before_frag, fragment) = match rest.split_once('#') {
        Some((a, b)) => (a, b.to_string()),
        None => (rest, String::new()),
    };
    let (before_query, query) = match before_frag.split_once('?') {
        Some((a, b)) => (a, b.to_string()),
        None => (before_frag, String::new()),
    };
    let (netloc, path) = if let Some(after) = before_query.strip_prefix("//") {
        let split_at = after.find('/').unwrap_or(after.len());
        (&after[..split_at], after[split_at..].to_string())
    } else {
        ("", before_query.to_string())
    };
    let (has_auth, username, password, hostport) = if let Some((ui, hp)) = netloc.rsplit_once('@') {
        let (u, p) = ui.split_once(':').unwrap_or((ui, ""));
        (true, u.to_string(), p.to_string(), hp)
    } else {
        (false, String::new(), String::new(), netloc)
    };
    let (hostname, port) = if hostport.starts_with('[') {
        let close = hostport.find(']')?;
        let host = hostport[1..close].to_lowercase();
        let tail = &hostport[close + 1..];
        let port = if let Some(ps) = tail.strip_prefix(':') {
            if ps.is_empty() {
                None
            } else {
                if !ps.bytes().all(|b| b.is_ascii_digit()) {
                    return None;
                }
                let p: u32 = ps.parse().ok()?;
                if p > 65535 {
                    return None;
                }
                Some(p as u16)
            }
        } else if tail.is_empty() {
            None
        } else {
            return None;
        };
        (host, port)
    } else if hostport.contains('[') || hostport.contains(']') {
        return None;
    } else if let Some((h, ps)) = hostport.split_once(':') {
        let port = if ps.is_empty() {
            None
        } else {
            if !ps.bytes().all(|b| b.is_ascii_digit()) {
                return None;
            }
            let p: u32 = ps.parse().ok()?;
            if p > 65535 {
                return None;
            }
            Some(p as u16)
        };
        (h.to_lowercase(), port)
    } else {
        (hostport.to_lowercase(), None)
    };
    Some(SplitUrl {
        scheme,
        has_auth,
        username,
        password,
        netloc: netloc.to_string(),
        hostname,
        port,
        path,
        query,
        fragment,
    })
}

/// Mirror `urllib.parse.urlsplit` structural validation (raises `ValueError` for bad
/// IPv6 brackets), while deferring port validation to `parse_split_port`.
pub fn py_urlsplit_parts(url: &str) -> Result<SplitParts, String> {
    let trimmed = url.trim_start_matches(|c: char| (c as u32) <= 0x20);
    let cleaned: String = trimmed
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let s = cleaned.as_str();
    let (scheme, rest) = if let Some(idx) = s.find(':') {
        let cand = &s[..idx];
        let valid_scheme = !cand.is_empty()
            && cand.as_bytes()[0].is_ascii_alphabetic()
            && cand
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'));
        if valid_scheme {
            (cand.to_ascii_lowercase(), &s[idx + 1..])
        } else {
            (String::new(), s)
        }
    } else {
        (String::new(), s)
    };
    let (before_frag, _) = rest.split_once('#').unwrap_or((rest, ""));
    let (before_query, _) = before_frag.split_once('?').unwrap_or((before_frag, ""));
    let netloc = if let Some(after) = before_query.strip_prefix("//") {
        let split_at = after.find('/').unwrap_or(after.len());
        &after[..split_at]
    } else {
        ""
    };
    if netloc.contains('[') != netloc.contains(']') {
        return Err("ValueError: Invalid IPv6 URL".to_string());
    }
    let (username, password, hostport) = if let Some((ui, hp)) = netloc.rsplit_once('@') {
        let (u, p) = ui.split_once(':').unwrap_or((ui, ""));
        (u.to_string(), p.to_string(), hp)
    } else {
        (String::new(), String::new(), netloc)
    };
    let (hostname, raw_port) = if hostport.starts_with('[') {
        let Some(close) = hostport.find(']') else {
            return Err("ValueError: Invalid IPv6 URL".to_string());
        };
        let host = hostport[1..close].to_lowercase();
        let addr_part = host.split_once('%').map_or(host.as_str(), |(a, _)| a);
        if addr_part.parse::<std::net::Ipv4Addr>().is_ok() {
            return Err("ValueError: An IPv4 address cannot be in brackets".to_string());
        }
        if addr_part.parse::<std::net::Ipv6Addr>().is_err() {
            let mut repr = String::new();
            py_str_repr(&host, &mut repr);
            return Err(format!(
                "ValueError: {repr} does not appear to be an IPv4 or IPv6 address"
            ));
        }
        let tail = &hostport[close + 1..];
        if !tail.is_empty() && !tail.starts_with(':') {
            return Err("ValueError: Invalid IPv6 URL".to_string());
        }
        let raw_port = tail.strip_prefix(':').map(ToString::to_string);
        (host, raw_port)
    } else if hostport.contains('[') || hostport.contains(']') {
        return Err("ValueError: Invalid IPv6 URL".to_string());
    } else if let Some((h, ps)) = hostport.split_once(':') {
        (h.to_lowercase(), Some(ps.to_string()))
    } else {
        (hostport.to_lowercase(), None)
    };
    Ok(SplitParts {
        scheme,
        username,
        password,
        hostname,
        raw_port,
    })
}

pub fn parse_split_port(raw_port: Option<&str>) -> Result<Option<u16>, String> {
    let Some(ps) = raw_port else {
        return Ok(None);
    };
    if ps.is_empty() {
        return Ok(None);
    }
    if !ps.bytes().all(|b| b.is_ascii_digit()) {
        return Err(format!(
            "ValueError: Port could not be cast to integer value as '{ps}'"
        ));
    }
    let p: u32 = ps
        .parse()
        .map_err(|_| "ValueError: Port out of range 0-65535".to_string())?;
    if p > 65535 {
        return Err("ValueError: Port out of range 0-65535".to_string());
    }
    Ok(Some(p as u16))
}

pub fn unsplit_url(scheme: &str, netloc: &str, path: &str, query: &str, fragment: &str) -> String {
    let mut out = String::with_capacity(
        scheme.len() + netloc.len() + path.len() + query.len() + fragment.len() + 8,
    );
    if !scheme.is_empty() {
        out.push_str(scheme);
        out.push(':');
    }
    if !netloc.is_empty()
        || (!scheme.is_empty() && path.starts_with('/'))
        || matches!(
            scheme,
            "http" | "https" | "socks4" | "socks4a" | "socks5" | "socks5h"
        )
    {
        out.push_str("//");
        out.push_str(netloc);
    }
    out.push_str(path);
    if !query.is_empty() {
        out.push('?');
        out.push_str(query);
    }
    if !fragment.is_empty() {
        out.push('#');
        out.push_str(fragment);
    }
    out
}

/// Playwright proxy dict via `normalize_proxy_url` + `urlsplit` (`browser_session._playwright_proxy`).
pub fn playwright_proxy_normalized(proxy: &Value) -> Result<Option<Value>, String> {
    let raw = py_str_or_empty(proxy);
    let value = normalize_proxy_str(&raw, "http");
    if value.is_empty() {
        return Ok(None);
    }
    let parsed = py_urlsplit_parts(&value)?;
    let port = parse_split_port(parsed.raw_port.as_deref())?;
    let scheme = if parsed.scheme == "socks5h" {
        "socks5"
    } else if parsed.scheme.is_empty() {
        "http"
    } else {
        parsed.scheme.as_str()
    };
    let mut server = format!("{scheme}://{}", parsed.hostname);
    if let Some(p) = port
        && p != 0
    {
        server.push(':');
        server.push_str(&p.to_string());
    }
    let mut result = Map::with_capacity(3);
    result.insert("server".to_string(), Value::String(server));
    if !parsed.username.is_empty() {
        result.insert(
            "username".to_string(),
            Value::String(percent_decode(&parsed.username)),
        );
    }
    if !parsed.password.is_empty() {
        result.insert(
            "password".to_string(),
            Value::String(percent_decode(&parsed.password)),
        );
    }
    Ok(Some(Value::Object(result)))
}

/// Playwright proxy dict via strict `urlsplit` (`capability_browser._playwright_proxy`).
pub fn playwright_proxy_urlsplit_strict(proxy: &Value) -> Result<Option<Value>, String> {
    let raw = py_str_or_empty(proxy);
    let value = py_trim(&raw);
    if value.is_empty() {
        return Ok(None);
    }
    let parsed = match py_urlsplit_parts(value) {
        Ok(p) => p,
        Err(_) => return Ok(None),
    };
    if parsed.scheme.is_empty() || parsed.hostname.is_empty() {
        return Ok(None);
    }
    let scheme = if parsed.scheme == "socks5h" {
        "socks5"
    } else {
        parsed.scheme.as_str()
    };
    let mut server = format!("{scheme}://{}", parsed.hostname);
    if let Some(port) = parse_split_port(parsed.raw_port.as_deref())?
        && port != 0
    {
        server.push(':');
        server.push_str(&port.to_string());
    }
    let mut result = Map::with_capacity(3);
    result.insert("server".to_string(), Value::String(server));
    if !parsed.username.is_empty() {
        result.insert(
            "username".to_string(),
            Value::String(percent_decode(&parsed.username)),
        );
    }
    if !parsed.password.is_empty() {
        result.insert(
            "password".to_string(),
            Value::String(percent_decode(&parsed.password)),
        );
    }
    Ok(Some(Value::Object(result)))
}

/// Playwright proxy dict via `urlparse` with optional `bypass` (`captcha_solver._playwright_proxy`).
pub fn playwright_proxy_urlparse(
    proxy_url: &Value,
    bypass: Option<&str>,
    unquote_creds: bool,
) -> Result<Option<Value>, String> {
    let raw = match proxy_url {
        Value::Null | Value::Bool(false) => return Ok(None),
        Value::Number(n)
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) =>
        {
            return Ok(None);
        }
        Value::Array(a) if a.is_empty() => return Ok(None),
        Value::Object(o) if o.is_empty() => return Ok(None),
        Value::String(s) => s.as_str(),
        _ => return Err("AttributeError: object has no attribute 'strip'".to_string()),
    };
    let trimmed = py_trim(raw);
    if trimmed.is_empty() {
        return Ok(None);
    }
    let Ok(parsed) = py_urlsplit_parts(trimmed) else {
        return Ok(None);
    };
    if parsed.hostname.is_empty() {
        return Ok(None);
    }
    let Ok(port) = parse_split_port(parsed.raw_port.as_deref()) else {
        return Ok(None);
    };
    let scheme_base = if parsed.scheme.is_empty() {
        "http".to_string()
    } else {
        parsed.scheme.replace("socks5h", "socks5")
    };
    let mut server = format!("{scheme_base}://{}", parsed.hostname);
    if let Some(p) = port
        && p != 0
    {
        server.push(':');
        server.push_str(&p.to_string());
    }
    let mut result = Map::with_capacity(4);
    result.insert("server".to_string(), Value::String(server));
    if let Some(b) = bypass {
        result.insert("bypass".to_string(), Value::String(b.to_string()));
    }
    if !parsed.username.is_empty() {
        let u = if unquote_creds {
            percent_decode(&parsed.username)
        } else {
            parsed.username
        };
        result.insert("username".to_string(), Value::String(u));
    }
    if !parsed.password.is_empty() {
        let p = if unquote_creds {
            percent_decode(&parsed.password)
        } else {
            parsed.password
        };
        result.insert("password".to_string(), Value::String(p));
    }
    Ok(Some(Value::Object(result)))
}

const HEX_LOWER_24: &[u8; 16] = b"0123456789abcdef";
const USER_SID_PREFIXES: &[&str] = &[
    "-sid-",
    "_sid_",
    "-sessid-",
    "_sessid_",
    "-session-",
    "_session_",
];
const PW_SID_PREFIXES: &[&str] = &[
    "-sid-",
    "_sid_",
    "-sessid-",
    "_sessid_",
    "-session-",
    "_session_",
    "_session-",
];

fn kookeey_pw_regex() -> Result<&'static Regex, String> {
    static CACHE: OnceLock<Result<Regex, String>> = OnceLock::new();
    CACHE
        .get_or_init(|| {
            Regex::new(
                r"\A(?P<base>.+?)-(?P<cc>[A-Za-z]{2})-(?P<sid>[A-Za-z0-9]+)-(?P<ttl>\d+[smhd])\n?\z",
            )
            .map_err(|e| format!("ValueError: {e}"))
        })
        .as_ref()
        .map_err(Clone::clone)
}

fn rebuild_split_credentials(
    parsed: &SplitUrl,
    username: &str,
    password: &str,
    original: &str,
) -> String {
    if parsed.hostname.is_empty() {
        return original.to_string();
    }
    let mut host = if parsed.hostname.contains(':') && !parsed.hostname.starts_with('[') {
        format!("[{}]", parsed.hostname)
    } else {
        parsed.hostname.clone()
    };
    if let Some(p) = parsed.port
        && p != 0
    {
        host.push(':');
        host.push_str(&p.to_string());
    }
    if !username.is_empty() {
        let mut auth = percent_encode(username);
        if !password.is_empty() {
            auth.push(':');
            auth.push_str(&percent_encode(password));
        }
        host = format!("{auth}@{host}");
    }
    let scheme = if parsed.scheme.is_empty() {
        "http"
    } else {
        &parsed.scheme
    };
    unsplit_url(scheme, &host, &parsed.path, &parsed.query, &parsed.fragment)
}

fn replace_first_sid(text: &str, prefixes: &[&str]) -> String {
    let lower = text.to_ascii_lowercase();
    let bytes = text.as_bytes();
    let mut best: Option<(usize, usize)> = None;
    for pref in prefixes {
        let mut from = 0;
        while let Some(rel) = lower[from..].find(pref) {
            let start = from + rel + pref.len();
            let mut end = start;
            while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
                end += 1;
            }
            let boundary_ok = end == bytes.len() || matches!(bytes[end], b'_' | b'-');
            if end > start && boundary_ok && best.is_none_or(|(b, _)| start < b) {
                best = Some((start, end));
                break;
            }
            from = from + rel + 1;
        }
    }
    if let Some((s, e)) = best {
        format!("{}SESSION{}", &text[..s], &text[e..])
    } else {
        text.to_string()
    }
}

fn replace_first_rola_sid(text: &str) -> String {
    let bytes = text.as_bytes();
    for (i, &b) in bytes.iter().enumerate() {
        if b != b'_' {
            continue;
        }
        let start = i + 1;
        let mut end = start;
        while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
            end += 1;
        }
        if end == start {
            continue;
        }
        let rest = &text[end..];
        for tag in ["-region-", "-geo-", "-country-"] {
            if let Some(after) = rest.strip_prefix(tag)
                && after.len() >= 2
                && after.as_bytes()[0].is_ascii_alphabetic()
                && after.as_bytes()[1].is_ascii_alphabetic()
                && (after.len() == 2 || matches!(after.as_bytes()[2], b'_' | b':'))
            {
                return format!("{}SESSION{}", &text[..start], &text[end..]);
            }
        }
    }
    text.to_string()
}

/// Canonical `strip_session_id` matching `sms_tool/proxy/entry.py::strip_session_id`.
pub fn strip_session_id_url(proxy: &str) -> Result<String, String> {
    let value = normalize_proxy_str(proxy, "http");
    if value.is_empty() {
        return Ok(String::new());
    }
    let Some(parsed) = py_urlsplit(&value) else {
        return Ok(value);
    };
    let mut username = percent_decode(&parsed.username);
    let mut password = percent_decode(&parsed.password);
    if username.is_empty() && password.is_empty() {
        return Ok(value);
    }
    username = replace_first_sid(&username, USER_SID_PREFIXES);
    username = replace_first_rola_sid(&username);
    let rx = kookeey_pw_regex()?;
    if let Some(caps) = rx.captures(&password) {
        password = format!("{}-{}-SESSION-{}", &caps["base"], &caps["cc"], &caps["ttl"]);
    } else {
        password = replace_first_sid(&password, PW_SID_PREFIXES);
    }
    Ok(rebuild_split_credentials(
        &parsed, &username, &password, &value,
    ))
}

/// 24-hex SHA-256 stage proxy key matching `sms_tool/proxy/stage_health.py::proxy_key`.
pub fn stage_proxy_key_hex(proxy: &str) -> Result<String, String> {
    let stripped = strip_session_id_url(proxy)?;
    if stripped.is_empty() {
        return Ok("direct".to_string());
    }
    let digest = Sha256::digest(stripped.as_bytes());
    let mut out = String::with_capacity(24);
    for &b in &digest[..12] {
        out.push(HEX_LOWER_24[(b >> 4) as usize] as char);
        out.push(HEX_LOWER_24[(b & 0x0f) as usize] as char);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn shared_proxy_parse_and_playwright_variants() {
        assert_eq!(
            normalize_proxy_url_first("proxy.example:8080:u:p", "http"),
            "http://u:p@proxy.example:8080"
        );
        assert_eq!(
            playwright_proxy_normalized(&json!("socks5h://u%401:p%3A2@127.0.0.1:10808")).unwrap(),
            Some(json!({
                "server": "socks5://127.0.0.1:10808",
                "username": "u@1",
                "password": "p:2",
            }))
        );
        assert_eq!(
            playwright_proxy_urlparse(
                &json!("socks5h://u:p@127.0.0.1:1080"),
                Some("127.0.0.1,localhost"),
                false,
            )
            .unwrap(),
            Some(json!({
                "server": "socks5://127.0.0.1:1080",
                "bypass": "127.0.0.1,localhost",
                "username": "u",
                "password": "p",
            }))
        );
        assert!(playwright_proxy_urlsplit_strict(&json!("http://host:99999")).is_err());
    }
}
