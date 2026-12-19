//! Rust port of deactivation and relogin state classifiers from
//! `sms_tool/accounts/recovery_state.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::Value;

use crate::units::account_terminal::port::text_has_account_deactivated;

const NO_CODE_SPENT_MARKERS: [&str; 3] = [
    "existing_login_password_verify_failed",
    "existing_login_password_required",
    "existing_login_password_step_unknown",
];

const CODE_PHASE_MARKERS: [&str; 4] = ["otp", "email_code", "verification_code", "mailbox"];

const PRE_OTP_RETRY_MARKERS: [&str; 9] = [
    "session_circuit_open",
    "missing_csrf_token",
    "existing_login_continue_failed:429",
    "existing_login_continue_failed:403",
    "existing_login_continue_failed:502",
    "existing_login_continue_failed:503",
    "existing_login_continue_failed:504",
    "edge_challenge",
    "connect tunnel failed",
];

const TRANSIENT_TRANSPORT_MARKERS: [&str; 16] = [
    "tls connect error",
    "openssl_internal",
    "timed out",
    "timeout",
    "connection reset",
    "connection refused",
    "connection aborted",
    "failed to connect",
    "proxy",
    "curl: (7)",
    "curl: (28)",
    "curl: (35)",
    "curl: (52)",
    "curl: (56)",
    "ns_error_abort",
    "navigation aborted",
];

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

fn status_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r#""status"\s*:\s*(\d{3})"#).expect("valid status regex"))
}

fn code_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r#""code"\s*:\s*"([A-Za-z0-9_\-]{1,40})""#).expect("valid code regex")
    })
}

fn py_str_or_empty(v: Option<&Value>) -> String {
    match v {
        None | Some(Value::Null) | Some(Value::Bool(false)) => String::new(),
        Some(Value::Bool(true)) => "True".to_string(),
        Some(Value::Number(n)) => {
            if n.as_f64() == Some(0.0) {
                String::new()
            } else {
                n.to_string()
            }
        }
        Some(Value::String(s)) => s.clone(),
        Some(Value::Array(a)) if a.is_empty() => String::new(),
        Some(Value::Object(o)) if o.is_empty() => String::new(),
        Some(other) => other.to_string(),
    }
}

pub fn value_has_deactivated_marker(v: Option<&Value>) -> Result<bool, String> {
    let Some(val) = v else {
        return Ok(false);
    };
    match val {
        Value::Null | Value::Bool(_) | Value::Number(_) => Ok(false),
        Value::String(s) => text_has_account_deactivated(Some(s.clone())),
        other => text_has_account_deactivated(Some(other.to_string())),
    }
}

pub fn is_permanently_deactivated(account: Value) -> Result<bool, String> {
    let Value::Object(map) = account else {
        return Ok(false);
    };
    for key in ["status", "error", "account_scan_status"] {
        if value_has_deactivated_marker(map.get(key))? {
            return Ok(true);
        }
    }
    if let Some(Value::Object(term)) = map.get("terminal_failure")
        && (value_has_deactivated_marker(term.get("code"))?
            || value_has_deactivated_marker(term.get("reason"))?)
    {
        return Ok(true);
    }
    let raw_json = py_str_or_empty(map.get("raw_json"));
    let trimmed = raw_json.trim();
    if !trimmed.is_empty()
        && let Ok(Value::Object(parsed)) = serde_json::from_str::<Value>(trimmed)
    {
        for key in ["status", "error", "account_scan_status"] {
            if value_has_deactivated_marker(parsed.get(key))? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

pub fn relogin_spent_email_code_map(map: &serde_json::Map<String, Value>) -> bool {
    let mut errors: Vec<String> = Vec::new();
    if let Some(Value::Array(attempts)) = map.get("attempts")
        && !attempts.is_empty()
    {
        for attempt in attempts {
            if let Value::Object(att_map) = attempt {
                errors.push(py_str_or_empty(att_map.get("error")).to_lowercase());
            }
        }
    }
    if errors.is_empty() {
        errors.push(py_str_or_empty(map.get("error")).to_lowercase());
    }
    for err in errors {
        if err.is_empty() {
            continue;
        }
        if NO_CODE_SPENT_MARKERS.iter().any(|m| err.contains(m)) {
            continue;
        }
        if CODE_PHASE_MARKERS.iter().any(|m| err.contains(m)) {
            return true;
        }
    }
    false
}

pub fn relogin_spent_email_code(relogin: Value) -> Result<bool, String> {
    let Value::Object(map) = relogin else {
        return Ok(false);
    };
    Ok(relogin_spent_email_code_map(&map))
}

pub fn is_pre_otp_proxy_retryable(result: Value) -> Result<bool, String> {
    let Value::Object(map) = &result else {
        return Ok(false);
    };
    if py_truthy(map.get("ok")) || py_truthy(map.get("terminal")) {
        return Ok(false);
    }
    let dumped = serde_json::to_string(&result).unwrap_or_default();
    if text_has_account_deactivated(Some(dumped))? {
        return Ok(false);
    }
    let raw_error = py_str_or_empty(map.get("error"));
    if raw_error == "mailbox_auth_invalid" {
        return Ok(false);
    }
    if relogin_spent_email_code_map(map) {
        return Ok(false);
    }
    let lowered = if raw_error.is_ascii() {
        raw_error.to_ascii_lowercase()
    } else {
        raw_error.to_lowercase()
    };
    if PRE_OTP_RETRY_MARKERS.iter().any(|m| lowered.contains(m)) {
        return Ok(true);
    }
    Ok(TRANSIENT_TRANSPORT_MARKERS
        .iter()
        .any(|m| lowered.contains(m)))
}

fn relogin_attempt_shape_map(attempt: Option<&serde_json::Map<String, Value>>) -> String {
    let mode = attempt
        .map(|m| py_str_or_empty(m.get("mode")))
        .unwrap_or_default();
    let error = attempt
        .map(|m| py_str_or_empty(m.get("error")))
        .unwrap_or_default();
    let head_raw = error.split('{').next().unwrap_or("").trim();
    let head: String = head_raw.chars().take(80).collect();
    let mut marks: Vec<String> = Vec::new();
    if let Some(cap) = status_re().captures(&error)
        && let Some(m) = cap.get(1)
    {
        marks.push(format!("status={}", m.as_str()));
    }
    if let Some(cap) = code_re().captures(&error)
        && let Some(m) = cap.get(1)
    {
        marks.push(format!("code={}", m.as_str()));
    }
    let last_status = attempt
        .map(|m| py_str_or_empty(m.get("last_status")))
        .unwrap_or_default();
    let last_trimmed = last_status.trim();
    if !last_trimmed.is_empty() {
        marks.push(format!("last={last_trimmed}"));
    }
    if marks.is_empty() {
        format!("{mode}={head}")
    } else {
        format!("{mode}={head}({})", marks.join(","))
    }
}

pub fn relogin_failure_shape(relogin: Value) -> Result<String, String> {
    let map_opt = match &relogin {
        Value::Object(m) => Some(m),
        _ => None,
    };
    let mut parts: Vec<String> = Vec::new();
    if let Some(map) = map_opt
        && let Some(Value::Array(attempts)) = map.get("attempts")
    {
        for attempt in attempts {
            if let Value::Object(att_map) = attempt {
                parts.push(relogin_attempt_shape_map(Some(att_map)));
            }
        }
    }
    if parts.is_empty() {
        parts.push(relogin_attempt_shape_map(map_opt));
    }
    Ok(parts.join("|"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn permanent_deactivation_checks_top_level_terminal_and_raw_json() {
        assert!(!is_permanently_deactivated(json!(null)).unwrap());
        assert!(!is_permanently_deactivated(json!({"status": "registered"})).unwrap());
        assert!(is_permanently_deactivated(json!({"status": "account_deactivated"})).unwrap());
        assert!(
            is_permanently_deactivated(json!({
                "status": "at_invalid",
                "terminal_failure": {"code": "account_deatived"}
            }))
            .unwrap()
        );
        assert!(
            is_permanently_deactivated(json!({
                "status": "registered",
                "raw_json": r#"{"error":"Your account has been deleted"}"#
            }))
            .unwrap()
        );
    }

    #[test]
    fn relogin_code_phase_and_shape_match_python() {
        assert!(
            !relogin_spent_email_code(
                json!({"error": "existing_login_password_required_before_otp"})
            )
            .unwrap()
        );
        assert!(relogin_spent_email_code(json!({"error": "email_otp_timeout"})).unwrap());
        let shape = relogin_failure_shape(json!({
            "attempts": [
                {
                    "mode": "chatgpt_email_otp",
                    "error": r#"login_failed {"status": 403, "code": "invalid_otp"}"#,
                    "last_status": "403"
                }
            ]
        }))
        .unwrap();
        assert_eq!(
            shape,
            "chatgpt_email_otp=login_failed(status=403,code=invalid_otp,last=403)"
        );
        assert!(
            is_pre_otp_proxy_retryable(
                json!({"ok": false, "error": "session_circuit_open:http_429"})
            )
            .unwrap()
        );
        assert!(
            is_pre_otp_proxy_retryable(
                json!({"ok": false, "error": "curl: (35) TLS connect error"})
            )
            .unwrap()
        );
        assert!(
            !is_pre_otp_proxy_retryable(json!({"ok": false, "error": "email_otp_timeout"}))
                .unwrap()
        );
        assert!(
            !is_pre_otp_proxy_retryable(json!({"ok": false, "error": "account_deactivated"}))
                .unwrap()
        );
    }
}
