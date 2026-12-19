//! Rust port of `proxy_egress_key` from `sms_tool/accounts/account_identity.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::Value;
use sms_py_common::proxy::{
    normalize_proxy_str as normalize_proxy_url_str, parse_split_port, py_urlsplit_parts,
};
use sms_py_common::pytext::{percent_decode, py_str_or_empty, py_trim};

struct IdentityRegexes {
    user_sid: Regex,
    rola_sid: Regex,
    kookeey_pw: Regex,
}

fn rx() -> &'static IdentityRegexes {
    static CACHE: OnceLock<IdentityRegexes> = OnceLock::new();
    CACHE.get_or_init(|| IdentityRegexes {
        user_sid: Regex::new(
            r"(?i)(?:-sid-|_sid_|-sess-|_sess_|-sessid-|_sessid_|-session-|_session_)([A-Za-z0-9]+)(?:[_-]|$)",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
        rola_sid: Regex::new(
            r"_([A-Za-z0-9]+)-(?:region|geo|country)-[A-Za-z]{2}(?:[_:]|$)",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
        kookeey_pw: Regex::new(
            r"^(?P<base>.+?)-(?P<cc>[A-Za-z]{2})-(?P<sid>[A-Za-z0-9]+)-(?P<ttl>\d+[smhd])$",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
    })
}

struct SplitUrl {
    scheme: String,
    username: String,
    password: String,
    hostname: String,
    port: Option<u16>,
}

fn py_urlsplit_strict(url: &str) -> Result<SplitUrl, String> {
    let parts = py_urlsplit_parts(url)?;
    let port = parse_split_port(parts.raw_port.as_deref())?;
    Ok(SplitUrl {
        scheme: parts.scheme,
        username: parts.username,
        password: parts.password,
        hostname: parts.hostname,
        port,
    })
}

fn session_parts(parsed: &SplitUrl) -> (&'static str, String) {
    let username = percent_decode(&parsed.username);
    let password = percent_decode(&parsed.password);
    let regs = rx();
    if let Some(caps) = regs.user_sid.captures(&username) {
        return ("username_sid", caps[1].to_string());
    }
    if let Some(caps) = regs.rola_sid.captures(&username) {
        return ("rola_sid", caps[1].to_string());
    }
    if let Some(caps) = regs.kookeey_pw.captures(&password) {
        return ("password_sid", caps["sid"].to_string());
    }
    ("", String::new())
}

pub fn proxy_egress_key(proxy: serde_json::Value) -> Result<String, String> {
    let raw = py_str_or_empty(&proxy);
    let normalized = normalize_proxy_url_str(&raw, "http");
    if normalized.is_empty() {
        return Ok(String::new());
    }
    let parsed = py_urlsplit_strict(&normalized)?;
    let (_, session_id_raw) = session_parts(&parsed);
    let scheme = if parsed.scheme.is_empty() {
        "http".to_string()
    } else {
        parsed.scheme.to_lowercase()
    };
    let host = parsed.hostname.to_lowercase();
    let port = parsed.port.unwrap_or(0);
    let endpoint = format!("{scheme}://{host}:{port}");
    let session_id = py_trim(&session_id_raw);
    if session_id.is_empty() {
        Ok(endpoint)
    } else {
        Ok(format!("{endpoint}|sid={session_id}"))
    }
}

#[inline]
fn b64_val(b: u8) -> Option<u8> {
    match b {
        b'A'..=b'Z' => Some(b - b'A'),
        b'a'..=b'z' => Some(b - b'a' + 26),
        b'0'..=b'9' => Some(b - b'0' + 52),
        b'+' | b'-' => Some(62),
        b'/' | b'_' => Some(63),
        _ => None,
    }
}

fn py_urlsafe_b64decode_ascii(segment: &str) -> Option<Vec<u8>> {
    if !segment.is_ascii() {
        return None;
    }
    let pad_len = (4 - (segment.len() % 4)) % 4;
    let mut buf: Vec<u8> = Vec::with_capacity(segment.len() + pad_len);
    buf.extend_from_slice(segment.as_bytes());
    buf.resize(segment.len() + pad_len, b'=');

    let mut out = Vec::with_capacity(buf.len() * 3 / 4);
    let mut quad = [0u8; 4];
    let mut qlen = 0usize;
    let mut eq_seen = 0usize;

    for &b in &buf {
        if b == b'=' {
            if qlen >= 2 {
                eq_seen += 1;
                if qlen + eq_seen >= 4 {
                    break;
                }
            }
            continue;
        }
        if eq_seen > 0 {
            continue;
        }
        if let Some(v) = b64_val(b) {
            quad[qlen] = v;
            qlen += 1;
            if qlen == 4 {
                out.push((quad[0] << 2) | (quad[1] >> 4));
                out.push((quad[1] << 4) | (quad[2] >> 2));
                out.push((quad[2] << 6) | quad[3]);
                qlen = 0;
            }
        }
    }

    match (qlen, eq_seen) {
        (0, _) => Some(out),
        (2, e) if e >= 2 => {
            out.push((quad[0] << 2) | (quad[1] >> 4));
            Some(out)
        }
        (3, e) if e >= 1 => {
            out.push((quad[0] << 2) | (quad[1] >> 4));
            out.push((quad[1] << 4) | (quad[2] >> 2));
            Some(out)
        }
        _ => None,
    }
}

fn pick_claim_account_id(map: &serde_json::Map<String, Value>) -> String {
    let raw = map
        .get("chatgpt_account_id")
        .map(py_str_or_empty)
        .filter(|s| !s.is_empty())
        .or_else(|| {
            map.get("chatgptAccountId")
                .map(py_str_or_empty)
                .filter(|s| !s.is_empty())
        })
        .unwrap_or_default();
    py_trim(&raw).to_string()
}

pub fn chatgpt_account_id_from_token(value: String) -> Result<String, String> {
    let token = py_trim(&value);
    let mut parts = token.split('.');
    let _header = parts.next();
    let Some(segment) = parts.next() else {
        return Ok(String::new());
    };
    let Some(decoded) = py_urlsafe_b64decode_ascii(segment) else {
        return Ok(String::new());
    };
    let Ok(text) = std::str::from_utf8(&decoded) else {
        return Ok(String::new());
    };
    let Ok(Value::Object(map)) = serde_json::from_str::<Value>(text) else {
        return Ok(String::new());
    };
    if let Some(Value::Object(auth)) = map.get("https://api.openai.com/auth") {
        let account_id = pick_claim_account_id(auth);
        if !account_id.is_empty() {
            return Ok(account_id);
        }
    }
    Ok(pick_claim_account_id(&map))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn builds_egress_key() {
        assert_eq!(
            proxy_egress_key(json!(
                "http://user-region-US-sid-abc123-t-5:pw@gw.example:8000"
            ))
            .unwrap(),
            "http://gw.example:8000|sid=abc123"
        );
    }

    #[test]
    fn builds_egress_key_for_ipoasis_sess() {
        assert_eq!(
            proxy_egress_key(json!(
                "http://user-region-us-sess-abc987-sessTime-10:pw@gate-us.example:8668"
            ))
            .unwrap(),
            "http://gate-us.example:8668|sid=abc987"
        );
    }

    #[test]
    fn builds_egress_key_for_rola_sid() {
        assert_eq!(
            proxy_egress_key(json!(
                "socks5h://SYS505780cwo_7-country-us:pw@proxyus.rola.vip:2000"
            ))
            .unwrap(),
            "socks5h://proxyus.rola.vip:2000|sid=7"
        );
    }

    #[test]
    fn extracts_chatgpt_account_id_from_jwt() {
        let tok = "eyJhbGciOiJub25lIn0.eyJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOnsiY2hhdGdwdF9hY2NvdW50X2lkIjoiYWNjdC0xMjMifX0.sig";
        assert_eq!(
            chatgpt_account_id_from_token(tok.to_string()).unwrap(),
            "acct-123"
        );
    }
}
