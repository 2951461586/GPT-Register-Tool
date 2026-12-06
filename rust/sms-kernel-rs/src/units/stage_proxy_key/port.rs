//! Rust port of `proxy_key` from `sms_tool/proxy/stage_health.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use sha2::{Digest, Sha256};
use sms_py_common::proxy::{
    SplitUrl, normalize_proxy_str as normalize_str, py_urlsplit, unsplit_url,
};
use sms_py_common::pytext::{percent_decode, percent_encode};

const HEX_LOWER: &[u8; 16] = b"0123456789abcdef";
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

fn rebuild_credentials(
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

fn strip_session_id_internal(proxy: &str) -> Result<String, String> {
    let value = normalize_str(proxy, "http");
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
    Ok(rebuild_credentials(&parsed, &username, &password, &value))
}

pub fn proxy_key(proxy: Option<String>) -> Result<String, String> {
    let raw = proxy.unwrap_or_default();
    let stripped = strip_session_id_internal(&raw)?;
    if stripped.is_empty() {
        return Ok("direct".to_string());
    }
    let digest = Sha256::digest(stripped.as_bytes());
    let mut out = String::with_capacity(24);
    for &b in &digest[..12] {
        out.push(HEX_LOWER[(b >> 4) as usize] as char);
        out.push(HEX_LOWER[(b & 0x0f) as usize] as char);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_proxy_returns_direct_and_sticky_sessions_collapse() {
        assert_eq!(proxy_key(None).unwrap(), "direct");
        assert_eq!(proxy_key(Some("   ".into())).unwrap(), "direct");
        let k1 = proxy_key(Some(
            "http://user-region-us-sid-abc123:pass@gate.example.com:8000".into(),
        ))
        .unwrap();
        let k2 = proxy_key(Some(
            "http://user-region-us-sid-xyz789:pass@gate.example.com:8000".into(),
        ))
        .unwrap();
        assert_eq!(k1.len(), 24);
        assert_eq!(k1, k2);
    }
}
