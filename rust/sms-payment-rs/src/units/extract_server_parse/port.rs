//! Rust port of `_validate_api_base`, `_scrub_secret_text`, and `_parse_server_body`
//! in `sms_tool/pay_link/extract_server.py`.

#![forbid(unsafe_code)]

use serde_json::{Map, Value};
use sms_py_common::sanitize::compiled_policy;

const URL_KEYS: [&str; 9] = [
    "url",
    "pay_url",
    "payment_url",
    "checkout_url",
    "long_url",
    "approve_url",
    "provider_redirect_url",
    "link",
    "upi_uri",
];

const QR_KEYS: [&str; 4] = ["qr_data", "pix_qr_code", "qr_code", "qr_url"];

const LIST_KEYS: [&str; 2] = ["extracted_links", "links"];

const PASSTHROUGH_KEYS: [&str; 7] = [
    "currency",
    "amount",
    "cs_id",
    "order_id",
    "task_id",
    "target_country",
    "message",
];

fn validate_netloc_brackets(netloc: &str) -> bool {
    if netloc.is_empty() {
        return true;
    }
    let hostinfo = match netloc.rsplit_once('@') {
        Some((_, right)) => right,
        None => netloc,
    };
    let has_open = hostinfo.contains('[');
    let has_close = hostinfo.contains(']');
    if has_open != has_close {
        return false;
    }
    if has_open {
        let Some(after_open) = hostinfo.strip_prefix('[') else {
            return false;
        };
        let Some(close) = after_open.find(']') else {
            return false;
        };
        let host = &after_open[..close];
        let ip_part = host.split('%').next().unwrap_or(host);
        if ip_part.parse::<std::net::Ipv4Addr>().is_ok() {
            return false;
        }
        if ip_part.parse::<std::net::Ipv6Addr>().is_err() {
            return false;
        }
    }
    true
}

pub fn _validate_api_base(api_base: String) -> Result<bool, String> {
    let cleaned: String = api_base
        .trim_start_matches(|c: char| (c as u32) <= 0x20)
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let s = cleaned.as_str();
    let Some(idx) = s.find(':') else {
        return Ok(false);
    };
    let cand = &s[..idx];
    let valid_scheme = !cand.is_empty()
        && cand.as_bytes()[0].is_ascii_alphabetic()
        && cand
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'));
    if !valid_scheme {
        return Ok(false);
    }
    let scheme = cand.to_ascii_lowercase();
    if scheme != "http" && scheme != "https" {
        return Ok(false);
    }
    let rest = &s[idx + 1..];
    let (before_frag, _) = rest.split_once('#').unwrap_or((rest, ""));
    let (before_query, _) = before_frag.split_once('?').unwrap_or((before_frag, ""));
    let Some(after_slashes) = before_query.strip_prefix("//") else {
        return Ok(false);
    };
    let netloc = match after_slashes.find('/') {
        Some(pos) => &after_slashes[..pos],
        None => after_slashes,
    };
    if netloc.is_empty() {
        return Ok(false);
    }
    Ok(validate_netloc_brackets(netloc))
}

pub fn scrub_secret_str(text: &str, cdk: &str, access_token: &str) -> Result<String, String> {
    let mut cleaned = text.to_string();
    for secret in [cdk, access_token] {
        if !secret.is_empty() && cleaned.contains(secret) {
            cleaned = cleaned.replace(secret, "[REDACTED]");
        }
    }
    let policy = compiled_policy()?;
    Ok(policy.sanitize_string(cleaned))
}

pub fn _scrub_secret_text(
    text: Option<String>,
    cdk: Option<String>,
    access_token: Option<String>,
) -> Result<String, String> {
    scrub_secret_str(
        text.as_deref().unwrap_or(""),
        cdk.as_deref().unwrap_or(""),
        access_token.as_deref().unwrap_or(""),
    )
}

fn py_truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn py_str_or_empty(v: Option<&Value>) -> String {
    if !py_truthy(v) {
        return String::new();
    }
    match v.expect("truthy") {
        Value::Bool(true) => "True".to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

fn py_val_to_str(v: &Value) -> String {
    match v {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

fn as_bool(v: Option<&Value>) -> Option<bool> {
    match v? {
        Value::Bool(b) => Some(*b),
        Value::Number(n) => {
            let f = n.as_f64()?;
            if f == 0.0 {
                Some(false)
            } else if f == 1.0 {
                Some(true)
            } else {
                None
            }
        }
        Value::String(s) => match s.trim().to_lowercase().as_str() {
            "1" | "true" | "yes" | "y" => Some(true),
            "0" | "false" | "no" | "n" => Some(false),
            _ => None,
        },
        _ => None,
    }
}

fn extract_candidate_map(payload: &Value) -> Map<String, Value> {
    let Some(obj) = payload.as_object() else {
        return Map::new();
    };
    let mut merged = obj.clone();
    for nested_key in ["data", "result"] {
        if let Some(Value::Object(nested)) = obj.get(nested_key) {
            for (k, v) in nested {
                let replace_slot = match merged.get(k) {
                    None | Some(Value::Null) => true,
                    Some(Value::String(s)) => s.is_empty(),
                    Some(Value::Array(a)) => a.is_empty(),
                    _ => false,
                };
                if replace_slot {
                    merged.insert(k.clone(), v.clone());
                }
            }
        }
    }
    merged
}

fn first_nonempty_str(map: &Map<String, Value>, keys: &[&str]) -> String {
    for &k in keys {
        if let Some(Value::String(s)) = map.get(k) {
            let t = s.trim();
            if !t.is_empty() {
                return t.to_string();
            }
        }
    }
    String::new()
}

fn first_link_from_list(map: &Map<String, Value>) -> (String, String) {
    for &key in &LIST_KEYS {
        let Some(Value::Array(items)) = map.get(key) else {
            continue;
        };
        for item in items {
            match item {
                Value::String(s) if !s.trim().is_empty() => {
                    return (s.trim().to_string(), String::new());
                }
                Value::Object(sub) => {
                    let url = first_nonempty_str(sub, &URL_KEYS);
                    let qr = first_nonempty_str(sub, &QR_KEYS);
                    if !url.is_empty() || !qr.is_empty() {
                        return (url, qr);
                    }
                }
                _ => {}
            }
        }
    }
    (String::new(), String::new())
}

fn http_error_result(
    method: &str,
    status_code: i64,
    detail: &str,
    cdk: &str,
    access_token: &str,
) -> Result<Value, String> {
    let safe_detail = scrub_secret_str(detail, cdk, access_token)?;
    let (code, stage, retryable) = if matches!(status_code, 401 | 403) {
        ("extract_server_auth_failed", "extract_server_auth", false)
    } else if status_code == 429 {
        (
            "extract_server_rate_limited",
            "extract_server_request",
            true,
        )
    } else if status_code == 501 {
        (
            "extract_server_not_configured",
            "extract_server_config",
            false,
        )
    } else if (500..=599).contains(&status_code) {
        ("extract_server_unavailable", "extract_server_request", true)
    } else {
        ("extract_server_http_error", "extract_server_request", false)
    };
    let mut message = format!("extract link server returned HTTP {status_code}");
    if !safe_detail.is_empty() {
        let truncated: String = safe_detail.chars().take(400).collect();
        message = format!("{message}: {truncated}");
    }
    let mut out = Map::new();
    out.insert("ok".into(), Value::Bool(false));
    out.insert("status".into(), Value::String("failed".into()));
    out.insert("payment_method".into(), Value::String(method.to_string()));
    out.insert("source".into(), Value::String("extract_link_server".into()));
    out.insert("status_code".into(), Value::Number(status_code.into()));
    out.insert("error".into(), Value::String(message));
    out.insert("error_code".into(), Value::String(code.into()));
    out.insert("error_stage".into(), Value::String(stage.into()));
    out.insert("retryable".into(), Value::Bool(retryable));
    Ok(Value::Object(out))
}

pub enum RawServerBody {
    JsonText(String),
    Parsed(Value),
    Other,
}

pub fn parse_server_body_impl(
    method: &str,
    status_code: i64,
    raw_body: RawServerBody,
    cdk: &str,
    access_token: &str,
) -> Result<Value, String> {
    let (parsed, raw_str_opt) = match raw_body {
        RawServerBody::Parsed(v) => (v, None),
        RawServerBody::JsonText(s) => {
            let v = if s.trim().is_empty() {
                Value::Object(Map::new())
            } else {
                serde_json::from_str::<Value>(&s).unwrap_or_else(|_| Value::Object(Map::new()))
            };
            (v, Some(s))
        }
        RawServerBody::Other => (Value::Object(Map::new()), None),
    };

    let candidate = extract_candidate_map(&parsed);
    let first_err = [
        candidate.get("error"),
        candidate.get("detail"),
        candidate.get("message"),
    ]
    .into_iter()
    .find(|v| py_truthy(*v))
    .flatten();
    let mut detail = py_str_or_empty(first_err).trim().to_string();
    if detail.is_empty()
        && let Some(raw_s) = &raw_str_opt
    {
        detail = raw_s.trim().to_string();
    }

    if status_code >= 400 {
        return http_error_result(method, status_code, &detail, cdk, access_token);
    }

    if candidate.is_empty() {
        let mut out = Map::new();
        out.insert("ok".into(), Value::Bool(false));
        out.insert("status".into(), Value::String("failed".into()));
        out.insert("payment_method".into(), Value::String(method.to_string()));
        out.insert("source".into(), Value::String("extract_link_server".into()));
        out.insert("status_code".into(), Value::Number(status_code.into()));
        out.insert(
            "error".into(),
            Value::String("extract link server returned an empty or non-JSON response".into()),
        );
        out.insert(
            "error_code".into(),
            Value::String("extract_server_invalid_response".into()),
        );
        out.insert(
            "error_stage".into(),
            Value::String("extract_server_response".into()),
        );
        out.insert("retryable".into(), Value::Bool(true));
        return Ok(Value::Object(out));
    }

    let explicit_ok = as_bool(candidate.get("ok")).or_else(|| as_bool(candidate.get("success")));
    let mut url = first_nonempty_str(&candidate, &URL_KEYS);
    let mut qr_data = first_nonempty_str(&candidate, &QR_KEYS);
    let qr_path = py_str_or_empty(candidate.get("qr_path")).trim().to_string();
    if url.is_empty() && qr_data.is_empty() {
        let (list_url, list_qr) = first_link_from_list(&candidate);
        if url.is_empty() {
            url = list_url;
        }
        if qr_data.is_empty() {
            qr_data = list_qr;
        }
    }

    if explicit_ok == Some(false)
        || (explicit_ok.is_none() && url.is_empty() && qr_data.is_empty() && qr_path.is_empty())
    {
        let err_in = if detail.is_empty() {
            "extract link server rejected request"
        } else {
            detail.as_str()
        };
        let safe_error = scrub_secret_str(err_in, cdk, access_token)?;
        let code_cand = if py_truthy(candidate.get("error_code")) {
            py_str_or_empty(candidate.get("error_code"))
        } else {
            py_str_or_empty(candidate.get("code"))
        };
        let raw_code = code_cand.trim();
        let status_raw = if py_truthy(candidate.get("status")) {
            py_str_or_empty(candidate.get("status"))
        } else {
            "failed".to_string()
        };
        let status_trimmed = status_raw.trim();
        let retryable = as_bool(candidate.get("retryable")).unwrap_or(false);
        let mut out = Map::new();
        out.insert("ok".into(), Value::Bool(false));
        out.insert(
            "status".into(),
            Value::String(
                if status_trimmed.is_empty() {
                    "failed"
                } else {
                    status_trimmed
                }
                .to_string(),
            ),
        );
        out.insert("payment_method".into(), Value::String(method.to_string()));
        out.insert("source".into(), Value::String("extract_link_server".into()));
        out.insert("status_code".into(), Value::Number(status_code.into()));
        out.insert("error".into(), Value::String(safe_error));
        out.insert(
            "error_code".into(),
            Value::String(
                if raw_code.is_empty() {
                    "extract_server_rejected"
                } else {
                    raw_code
                }
                .to_string(),
            ),
        );
        out.insert(
            "error_stage".into(),
            Value::String("extract_server_response".into()),
        );
        out.insert("retryable".into(), Value::Bool(retryable));
        return Ok(Value::Object(out));
    }

    let status_raw = if py_truthy(candidate.get("status")) {
        py_str_or_empty(candidate.get("status"))
    } else {
        "completed".to_string()
    };
    let status_trimmed = status_raw.trim();
    let link_type_raw = if py_truthy(candidate.get("link_type")) {
        py_str_or_empty(candidate.get("link_type"))
    } else {
        format!("{method}_extract_server")
    };
    let mut result = Map::new();
    result.insert("ok".into(), Value::Bool(true));
    result.insert(
        "status".into(),
        Value::String(
            if status_trimmed.is_empty() {
                "completed"
            } else {
                status_trimmed
            }
            .to_string(),
        ),
    );
    result.insert("operation".into(), Value::String("extract_link".into()));
    result.insert("payment_method".into(), Value::String(method.to_string()));
    result.insert("source".into(), Value::String("extract_link_server".into()));
    result.insert(
        "link_type".into(),
        Value::String(link_type_raw.trim().to_string()),
    );
    result.insert("url".into(), Value::String(url));
    if !qr_data.is_empty() {
        result.insert("qr_data".into(), Value::String(qr_data));
    }
    if !qr_path.is_empty() {
        result.insert("qr_path".into(), Value::String(qr_path));
    }
    for &passthrough in &PASSTHROUGH_KEYS {
        let Some(val) = candidate.get(passthrough) else {
            continue;
        };
        if val.is_null() || matches!(val, Value::String(s) if s.is_empty()) {
            continue;
        }
        if passthrough == "message" {
            let scrubbed = scrub_secret_str(&py_val_to_str(val), cdk, access_token)?;
            result.insert(passthrough.into(), Value::String(scrubbed));
        } else {
            result.insert(passthrough.into(), val.clone());
        }
    }
    Ok(Value::Object(result))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn validates_http_and_https_bases() {
        assert!(_validate_api_base("https://pay.example.com".into()).unwrap());
        assert!(_validate_api_base("http://127.0.0.1:8080/api".into()).unwrap());
        assert!(_validate_api_base("https://[::1]:8443".into()).unwrap());
        assert!(!_validate_api_base("ftp://pay.example.com".into()).unwrap());
        assert!(!_validate_api_base("https:///no-host".into()).unwrap());
        assert!(!_validate_api_base("https://[bad".into()).unwrap());
        assert!(!_validate_api_base("".into()).unwrap());
    }
}
