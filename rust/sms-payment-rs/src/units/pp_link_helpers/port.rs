//! Rust port of proxy-template normalization and PayPal BA approve-URL helpers
//! from `sms_tool/payment/pp_link_helpers.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::Value;
use sms_py_common::proxy::{normalize_proxy_str as normalize_proxy_url_str, py_urlsplit};
use sms_py_common::pytext::{percent_decode, py_str_or_empty, py_trim};

struct RegexCache {
    host_port_left: Regex,
}

fn rx() -> &'static RegexCache {
    static CACHE: OnceLock<RegexCache> = OnceLock::new();
    CACHE.get_or_init(|| RegexCache {
        host_port_left: Regex::new(r"^[a-zA-Z0-9.\-]+:\d+(?:\n?\z)").expect("valid regex"),
    })
}

fn normalize_proxy_template_str(raw: &str) -> String {
    let proxy = py_trim(raw);
    if proxy.is_empty() {
        return String::new();
    }
    if !proxy.contains('@') {
        let parts: Vec<&str> = proxy.split(':').collect();
        if parts.len() == 4
            && parts[0].contains('.')
            && !parts[1].is_empty()
            && parts[1].chars().all(|c| c.is_numeric())
        {
            return normalize_proxy_url_str(
                &format!("{}:{}@{}:{}", parts[2], parts[3], parts[0], parts[1]),
                "http",
            );
        }
        return normalize_proxy_url_str(proxy, "http");
    }
    let parts: Vec<&str> = proxy.split('@').collect();
    if parts.len() != 2 {
        return normalize_proxy_url_str(proxy, "http");
    }
    let (left, right) = (parts[0], parts[1]);
    if rx().host_port_left.is_match(left) && left.split(':').next().is_some_and(|h| h.contains('.'))
    {
        return normalize_proxy_url_str(&format!("{right}@{left}"), "http");
    }
    normalize_proxy_url_str(proxy, "http")
}

pub fn normalize_proxy_template(template: serde_json::Value) -> Result<String, String> {
    let s = py_str_or_empty(&template);
    Ok(normalize_proxy_template_str(&s))
}

fn unquote_plus(s: &str) -> String {
    if !s.contains('%') && !s.contains('+') {
        return s.to_string();
    }
    let plus_replaced = s.replace('+', " ");
    percent_decode(&plus_replaced)
}

pub fn is_paypal_ba_approve_url(url: serde_json::Value) -> Result<bool, String> {
    let Value::String(raw) = url else {
        return Ok(false);
    };
    let Some(parsed) = py_urlsplit(&raw) else {
        return Ok(false);
    };
    let host = parsed.netloc.as_str();
    let is_paypal_host = host.eq_ignore_ascii_case("paypal.com")
        || (host.len() > 11
            && host.is_char_boundary(host.len() - 11)
            && host[host.len() - 11..].eq_ignore_ascii_case(".paypal.com"));
    if !is_paypal_host {
        return Ok(false);
    }
    let path = parsed.path.trim_end_matches('/');
    if !path.eq_ignore_ascii_case("/agreements/approve") {
        return Ok(false);
    }
    let mut ba_val: Option<String> = None;
    if !parsed.query.is_empty() {
        for pair in parsed.query.split('&') {
            if pair.is_empty() {
                continue;
            }
            let (k_raw, v_raw) = pair.split_once('=').unwrap_or((pair, ""));
            let is_ba_key =
                k_raw == "ba_token" || (k_raw.contains('%') && unquote_plus(k_raw) == "ba_token");
            if is_ba_key {
                ba_val = Some(unquote_plus(v_raw));
            }
        }
    }
    Ok(ba_val.is_some_and(|v| !py_trim(&v).is_empty()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn validates_paypal_ba_url() {
        assert!(
            is_paypal_ba_approve_url(json!(
                "https://www.paypal.com/agreements/approve?ba_token=BA-12345&x=1"
            ))
            .unwrap()
        );
        assert!(
            !is_paypal_ba_approve_url(json!(
                "https://evil-paypal.com.example/agreements/approve?ba_token=BA-12345"
            ))
            .unwrap()
        );
    }
}
