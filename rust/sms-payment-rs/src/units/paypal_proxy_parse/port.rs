//! Rust port of `is_retryable_network_error` and `_proxy_scheme_candidates`
//! from `sms_tool/paypal/proxy.py`.

#![forbid(unsafe_code)]

use sms_py_common::proxy::normalize_proxy_str as normalize_str;

const NETWORK_ERROR_MARKERS: [&str; 19] = [
    "timed out",
    "timeout",
    "connection aborted",
    "connection reset",
    "connection refused",
    "remote end closed",
    "remote disconnected",
    "unexpected_eof",
    "eof occurred",
    "ssleoferror",
    "max retries exceeded",
    "proxyerror",
    "unable to connect to proxy",
    "failed to connect",
    "curl: (7)",
    "curl: (28)",
    "curl: (35)",
    "curl: (52)",
    "curl: (56)",
];

pub fn is_retryable_network_error(err_text: Option<String>) -> Result<bool, String> {
    let Some(raw) = err_text else {
        return Ok(false);
    };
    if raw.len() < 7 {
        return Ok(false);
    }
    let lowered = if raw.is_ascii() {
        raw.to_ascii_lowercase()
    } else {
        raw.to_lowercase()
    };
    Ok(NETWORK_ERROR_MARKERS.iter().any(|m| lowered.contains(m)))
}

fn urlsplit_scheme(url: &str) -> String {
    let cleaned: String = url
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let Some(idx) = cleaned.find(':') else {
        return String::new();
    };
    let cand = &cleaned[..idx];
    if !cand.is_empty()
        && cand.as_bytes()[0].is_ascii_alphabetic()
        && cand
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
    {
        return cand.to_ascii_lowercase();
    }
    String::new()
}

pub fn _proxy_scheme_candidates(proxy: Option<String>) -> Result<Vec<String>, String> {
    let raw = proxy.unwrap_or_default();
    let value = normalize_str(&raw, "http");
    if value.is_empty() {
        return Ok(Vec::new());
    }
    let scheme = urlsplit_scheme(&value);
    let alternates: &[&str] = match scheme.as_str() {
        "http" => &["socks5h", "socks5"],
        "https" => &["http", "socks5h", "socks5"],
        "socks5" => &["socks5h", "http"],
        "socks5h" => &["socks5", "http"],
        _ => &[],
    };
    let Some((_, suffix)) = value.split_once("://") else {
        return Err("IndexError: list index out of range".to_string());
    };
    let mut out = Vec::with_capacity(1 + alternates.len());
    out.push(value.clone());
    for alt in alternates {
        let cand = format!("{alt}://{suffix}");
        if !out.contains(&cand) {
            out.push(cand);
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retryable_network_markers_match() {
        assert!(!is_retryable_network_error(None).unwrap());
        assert!(is_retryable_network_error(Some("curl: (35) SSL connect error".into())).unwrap());
        assert!(
            is_retryable_network_error(Some("HTTPSConnectionPool: Read timed out.".into()))
                .unwrap()
        );
        assert!(!is_retryable_network_error(Some("HTTP 403 Forbidden".into())).unwrap());
    }

    #[test]
    fn scheme_candidates_expand_in_order() {
        assert_eq!(
            _proxy_scheme_candidates(None).unwrap(),
            Vec::<String>::new()
        );
        assert_eq!(
            _proxy_scheme_candidates(Some("127.0.0.1:7897".into())).unwrap(),
            vec![
                "http://127.0.0.1:7897",
                "socks5h://127.0.0.1:7897",
                "socks5://127.0.0.1:7897"
            ]
        );
    }
}
