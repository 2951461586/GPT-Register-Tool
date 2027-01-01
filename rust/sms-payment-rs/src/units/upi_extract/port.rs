//! Rust port of the pure UPI extraction helpers in `sms_tool/upi_link/_extract.py`
//! and the page-identity scraper in `sms_tool/upi_link/session.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::Value;
use sms_py_common::pytext::{py_str_bridge_val, py_trim};

fn url_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| Regex::new(r#"https?://[^\s"'<>]+"#).expect("valid regex"))
}

fn data_image_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| {
        Regex::new(r"data:image/(?:png|svg\+xml|jpeg);base64,[A-Za-z0-9+/=]+").expect("valid regex")
    })
}

fn page_build_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| Regex::new(r#"(?i)<html[^>]*\bdata-build="([^"]+)""#).expect("valid regex"))
}

fn page_build_any_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| Regex::new(r#"(?i)\bdata-build="([^"]+)""#).expect("valid regex"))
}

fn page_seq_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| Regex::new(r#"(?i)<html[^>]*\bdata-seq="([^"]+)""#).expect("valid regex"))
}

fn page_seq_any_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| Regex::new(r#"(?i)\bdata-seq="(\d+)""#).expect("valid regex"))
}

fn page_seq_json_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| Regex::new(r#""buildNumber"\s*:\s*"?(\d{5,})"#).expect("valid regex"))
}

fn attestation_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| {
        Regex::new(r#""webDeploymentAttestation"\s*:\s*"([^"]+)""#).expect("valid regex")
    })
}

fn attestation_any_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: static literal regex; compilation cannot fail
    RE.get_or_init(|| {
        Regex::new(r#"[^A-Za-z0-9]webDeploymentAttestation[=:]\s*["']?([A-Za-z0-9._-]+)"#)
            .expect("valid regex")
    })
}

fn py_str_or_repr(value: &Value) -> String {
    if !is_py_truthy(value) {
        return String::new();
    }
    py_str_bridge_val(value)
}

/// `_upi_scrape_page_identity(html)` -> `(client_version, client_build, attestation)`.
pub fn upi_scrape_page_identity(value: &Value) -> Result<(String, String, String), String> {
    let text = py_str_or_repr(value);
    let mut version = String::new();
    let build_match = page_build_re()
        .captures(&text)
        .or_else(|| page_build_any_re().captures(&text));
    if let Some(caps) = build_match {
        let raw = py_trim(caps.get(1).map(|m| m.as_str()).unwrap_or(""));
        version = if raw.starts_with("prod-") {
            raw.to_string()
        } else {
            format!("prod-{raw}")
        };
    }
    let seq_match = page_seq_re()
        .captures(&text)
        .or_else(|| page_seq_any_re().captures(&text))
        .or_else(|| page_seq_json_re().captures(&text));
    let build = seq_match
        .map(|caps| py_trim(caps.get(1).map(|m| m.as_str()).unwrap_or("")).to_string())
        .unwrap_or_default();
    let mut attestation = String::new();
    if let Some(caps) = attestation_re()
        .captures(&text)
        .or_else(|| attestation_any_re().captures(&text))
        && let Some(matched) = caps.get(1).map(|m| m.as_str())
        && matched.contains('.')
    {
        attestation = py_trim(matched).to_string();
    }
    Ok((version, build, attestation))
}

fn collect_urls(value: &Value, out: &mut Vec<String>) {
    match value {
        Value::String(text) => {
            for m in url_re().find_iter(text) {
                out.push(m.as_str().trim_end_matches([',', ')', '.', ';', ']']).to_string());
            }
            for m in data_image_re().find_iter(text) {
                out.push(m.as_str().to_string());
            }
        }
        Value::Object(map) => {
            for child in map.values() {
                collect_urls(child, out);
            }
        }
        Value::Array(items) => {
            for child in items {
                collect_urls(child, out);
            }
        }
        _ => {}
    }
}

/// `_upi_collect_urls(payload)`.
pub fn upi_collect_urls(payload: serde_json::Value) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    collect_urls(&payload, &mut out);
    Ok(out)
}

fn is_py_truthy(value: &Value) -> bool {
    match value {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => {
            !(n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0))
        }
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(m) => !m.is_empty(),
    }
}
