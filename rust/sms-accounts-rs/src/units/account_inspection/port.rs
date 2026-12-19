//! Rust port of `decode_jwt_exp` from `sms_tool/accounts/account_inspection.py`.

#![forbid(unsafe_code)]

use serde_json::Value;

use crate::units::account_terminal::port::text_has_account_deactivated;
use sms_py_common::jwt::py_urlsafe_b64decode_ascii;
use sms_py_common::pytext::py_trim;

const MARKED_INVALID_MARKERS: [&str; 5] = [
    "at_invalid",
    "token_invalid",
    "token_expired",
    "401失效",
    "at失效",
];

fn py_str_repr(s: &str, out: &mut String) {
    let use_double = s.contains('\'') && !s.contains('"');
    let quote = if use_double { '"' } else { '\'' };
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\'' if !use_double => out.push_str("\\'"),
            '"' if use_double => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 || c as u32 == 0x7f => {
                use std::fmt::Write;
                let _ = write!(out, "\\x{:02x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
}

fn py_repr_into(value: &Value, out: &mut String) {
    match value {
        Value::Null => out.push_str("None"),
        Value::Bool(true) => out.push_str("True"),
        Value::Bool(false) => out.push_str("False"),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => py_str_repr(s, out),
        Value::Array(arr) => {
            out.push('[');
            for (idx, item) in arr.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                py_repr_into(item, out);
            }
            out.push(']');
        }
        Value::Object(obj) => {
            out.push('{');
            for (idx, (k, v)) in obj.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                py_str_repr(k, out);
                out.push_str(": ");
                py_repr_into(v, out);
            }
            out.push('}');
        }
    }
}

fn py_str_or_empty(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        Value::Bool(false) => String::new(),
        Value::Bool(true) => "True".to_string(),
        Value::Number(n) => {
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) {
                String::new()
            } else {
                n.to_string()
            }
        }
        Value::String(s) => s.clone(),
        Value::Array(a) if a.is_empty() => String::new(),
        Value::Object(o) if o.is_empty() => String::new(),
        other => {
            let mut out = String::new();
            py_repr_into(other, &mut out);
            out
        }
    }
}

pub fn decode_jwt_exp(token: serde_json::Value) -> Result<Option<f64>, String> {
    let owned = py_str_or_empty(&token);
    Ok(decode_jwt_exp_str(&owned))
}

fn decode_jwt_exp_str(owned: &str) -> Option<f64> {
    let mut raw = py_trim(owned);
    if raw.len() >= 7 && raw.as_bytes()[..7].eq_ignore_ascii_case(b"bearer ") {
        raw = py_trim(&raw[7..]);
    }
    if raw.is_empty() {
        return None;
    }
    let mut parts = raw.split('.');
    let _header = parts.next()?;
    let segment = parts.next()?;
    let _sig = parts.next()?;
    if parts.next().is_some() || segment.is_empty() {
        return None;
    }
    let decoded = py_urlsafe_b64decode_ascii(segment)?;
    let json_str = std::str::from_utf8(&decoded).ok()?;
    let Value::Object(payload) = serde_json::from_str::<Value>(json_str).ok()? else {
        return None;
    };
    let Value::Number(exp_num) = payload.get("exp")? else {
        return None;
    };
    let exp_float = exp_num.as_f64()?;
    if !exp_float.is_finite() {
        return None;
    }
    Some(exp_float)
}

// ---------------------------------------------------------------------------
// A4: Single-pass account inspection batch partitioner
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct AccountInspectRow {
    pub index: usize,
    pub email: String,
    pub status: Value,
    pub error: Value,
    pub account_scan_status: Value,
    pub quota_status: Value,
    pub promotion_status: Value,
    pub terminal_failure: Value,
    pub raw_json: String,
    pub access_token: Value,
}

#[derive(Debug, Default)]
pub struct PartitionBatchResult {
    pub candidates: Vec<(usize, String, &'static str)>,
    pub skipped_valid: Vec<(String, i64)>,
    pub skipped_deactivated: Vec<(String, &'static str, &'static str)>,
}

fn is_marked_token_invalid(row: &AccountInspectRow) -> bool {
    for val in [
        &row.status,
        &row.quota_status,
        &row.account_scan_status,
        &row.promotion_status,
    ] {
        let s = py_trim(&py_str_or_empty(val)).to_lowercase();
        if !s.is_empty() && MARKED_INVALID_MARKERS.contains(&s.as_str()) {
            return true;
        }
    }
    false
}

fn strip_bearer_owned(token: &Value) -> String {
    let owned = py_str_or_empty(token);
    let mut raw = py_trim(&owned);
    if raw.len() >= 7 && raw.as_bytes()[..7].eq_ignore_ascii_case(b"bearer ") {
        raw = py_trim(&raw[7..]);
    }
    raw.to_string()
}

pub fn _partition_accounts_batch(
    rows: &[AccountInspectRow],
    now_ts: f64,
    skew_seconds: i64,
) -> Result<PartitionBatchResult, String> {
    let skew = skew_seconds.max(0) as f64;
    let mut result = PartitionBatchResult::default();

    for row in rows {
        let email = py_trim(&row.email).to_lowercase();
        if email.is_empty() {
            continue;
        }
        let raw_trimmed = py_trim(&row.raw_json);
        let parsed_raw_obj = if raw_trimmed.is_empty() {
            None
        } else {
            match serde_json::from_str::<Value>(raw_trimmed) {
                Ok(Value::Object(map)) => Some(map),
                _ => None,
            }
        };

        // 1. Permanently deactivated check (single raw_json parse!)
        let mut deact_vals: Vec<Value> = Vec::with_capacity(8);
        deact_vals.push(row.status.clone());
        deact_vals.push(row.error.clone());
        deact_vals.push(row.account_scan_status.clone());
        if let Value::Object(ref tf) = row.terminal_failure {
            deact_vals.push(tf.get("code").cloned().unwrap_or(Value::Null));
            deact_vals.push(tf.get("reason").cloned().unwrap_or(Value::Null));
        }
        if let Some(ref parsed) = parsed_raw_obj {
            deact_vals.push(parsed.get("status").cloned().unwrap_or(Value::Null));
            deact_vals.push(parsed.get("error").cloned().unwrap_or(Value::Null));
            deact_vals.push(
                parsed
                    .get("account_scan_status")
                    .cloned()
                    .unwrap_or(Value::Null),
            );
        }
        let serialized = serde_json::to_string(&deact_vals).unwrap_or_default();
        if text_has_account_deactivated(Some(serialized))? {
            result
                .skipped_deactivated
                .push((email, "account_deactivated", "account_deactivated"));
            continue;
        }

        // 2. Token-revoked unrecoverable drop check (reuses parsed_raw_obj!)
        let revoked = [&row.terminal_failure]
            .into_iter()
            .chain(
                parsed_raw_obj
                    .as_ref()
                    .and_then(|m| m.get("terminal_failure")),
            )
            .any(|cand| {
                cand.as_object()
                    .and_then(|m| m.get("code"))
                    .is_some_and(|c| py_trim(&py_str_or_empty(c)) == "token_revoked")
            });
        if revoked {
            result.skipped_deactivated.push((
                email,
                "token_invalid",
                "token_revoked_unrecoverable",
            ));
            continue;
        }

        // 3. Single JWT exp decode + validity check
        let raw_token = strip_bearer_owned(&row.access_token);
        if raw_token.is_empty() {
            result.candidates.push((row.index, email, "missing_token"));
            continue;
        }
        let Some(exp) = decode_jwt_exp_str(&raw_token) else {
            result
                .candidates
                .push((row.index, email, "malformed_token"));
            continue;
        };
        if exp <= now_ts {
            result.candidates.push((row.index, email, "expired"));
            continue;
        }
        if exp <= now_ts + skew {
            result.candidates.push((row.index, email, "expiring_soon"));
            continue;
        }
        if is_marked_token_invalid(row) {
            result.candidates.push((row.index, email, "marked_invalid"));
            continue;
        }
        result.skipped_valid.push((email, exp as i64));
    }

    Ok(result)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn decodes_valid_jwt_exp_and_rejects_malformed() {
        // {"sub":"usr_1","exp":1893456000}
        let tok =
            "Bearer eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c3JfMSIsImV4cCI6MTg5MzQ1NjAwMH0.sig_part";
        assert_eq!(decode_jwt_exp(json!(tok)).unwrap(), Some(1_893_456_000.0));
        // {"exp":true} -> must reject bool!
        let bool_tok = "eyJhbGciOiJSUzI1NiJ9.eyJleHAiOnRydWV9.sig";
        assert_eq!(decode_jwt_exp(json!(bool_tok)).unwrap(), None);
        assert_eq!(decode_jwt_exp(json!("")).unwrap(), None);
        assert_eq!(decode_jwt_exp(json!("a.b")).unwrap(), None);
    }

    #[test]
    fn partitions_accounts_in_single_pass() {
        let valid_tok = "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ1c3JfMSIsImV4cCI6MTg5MzQ1NjAwMH0.sig";
        let rows = vec![
            AccountInspectRow {
                index: 0,
                email: "ok@example.com".into(),
                status: json!("registered"),
                error: Value::Null,
                account_scan_status: Value::Null,
                quota_status: Value::Null,
                promotion_status: Value::Null,
                terminal_failure: Value::Null,
                raw_json: String::new(),
                access_token: json!(valid_tok),
            },
            AccountInspectRow {
                index: 1,
                email: "dead@example.com".into(),
                status: Value::Null,
                error: Value::Null,
                account_scan_status: Value::Null,
                quota_status: Value::Null,
                promotion_status: Value::Null,
                terminal_failure: Value::Null,
                raw_json: r#"{"error":"account_deactivated"}"#.into(),
                access_token: json!(valid_tok),
            },
            AccountInspectRow {
                index: 2,
                email: "revoked@example.com".into(),
                status: Value::Null,
                error: Value::Null,
                account_scan_status: Value::Null,
                quota_status: Value::Null,
                promotion_status: Value::Null,
                terminal_failure: Value::Null,
                raw_json: r#"{"terminal_failure":{"code":"token_revoked"}}"#.into(),
                access_token: json!(valid_tok),
            },
            AccountInspectRow {
                index: 3,
                email: "marked@example.com".into(),
                status: Value::Null,
                error: Value::Null,
                account_scan_status: Value::Null,
                quota_status: json!("401失效"),
                promotion_status: Value::Null,
                terminal_failure: Value::Null,
                raw_json: String::new(),
                access_token: json!(valid_tok),
            },
        ];
        let out = _partition_accounts_batch(&rows, 1_700_000_000.0, 300).expect("ok");
        assert_eq!(
            out.skipped_valid,
            vec![("ok@example.com".into(), 1_893_456_000)]
        );
        assert_eq!(out.skipped_deactivated.len(), 2);
        assert_eq!(
            out.candidates,
            vec![(3, "marked@example.com".into(), "marked_invalid")]
        );
    }
}
