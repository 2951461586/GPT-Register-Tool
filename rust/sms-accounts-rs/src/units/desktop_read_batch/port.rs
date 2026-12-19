//! Rust batch session-JSON redaction and session-file state reader for `sms_tool/desktop/read.py`.
//!
//! Eliminates the per-row Python `_enc` -> `json.dumps` -> Rust -> `json.loads` -> `_dec`
//! round-trip during desktop account snapshots by parsing raw SQLite session JSON and
//! disk session files directly in Rust across worker threads with the GIL released.

#![forbid(unsafe_code)]

use std::fs;
use std::thread;

use serde_json::{Map, Value};
use sms_py_common::sanitize::{CompiledPolicy, compiled_policy};

use crate::units::store_normalize::port::{
    _jwt_account_type, _looks_codex_refresh_token, normalize_account_type_str, py_str_or_empty,
    trim_py_whitespace,
};

/// Parsed non-secret state extracted from a single session JSON file.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SessionFileState {
    pub has_access_token: bool,
    pub has_refresh_token: bool,
    pub account_type: String,
    pub at_probe_status_code: String,
}

fn sanitize_value(value: Value, key: &str, path: &str, policy: &CompiledPolicy) -> Value {
    policy.sanitize_json_value(value, key, path)
}

fn sanitize_one_raw_json(raw: &str, policy: &CompiledPolicy) -> Value {
    let parsed = serde_json::from_str::<Value>(raw).unwrap_or_else(|_| Value::Object(Map::new()));
    policy.sanitize_json_value(parsed, "", "")
}

fn worker_count(item_count: usize) -> usize {
    if item_count < 16 {
        return 1;
    }
    let cpus = thread::available_parallelism().map_or(1, usize::from);
    cpus.clamp(1, 8).min(item_count / 4).max(1)
}

/// Parse and sanitize a batch of raw session JSON strings directly in Rust.
pub fn _sanitize_raw_json_batch(raw_jsons: &[String]) -> Result<Vec<Value>, String> {
    let policy = compiled_policy()?;
    let workers = worker_count(raw_jsons.len());
    if workers <= 1 {
        return Ok(raw_jsons
            .iter()
            .map(|raw| sanitize_one_raw_json(raw, policy))
            .collect());
    }
    let chunk_size = raw_jsons.len().div_ceil(workers);
    let chunks: Vec<Vec<Value>> = thread::scope(|scope| {
        let handles: Vec<_> = raw_jsons
            .chunks(chunk_size)
            .map(|chunk| {
                scope.spawn(move || {
                    chunk
                        .iter()
                        .map(|raw| sanitize_one_raw_json(raw, policy))
                        .collect::<Vec<_>>()
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().expect("sanitize worker panicked"))
            .collect()
    });
    let mut out = Vec::with_capacity(raw_jsons.len());
    for mut part in chunks {
        out.append(&mut part);
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// A2: Single-pass desktop row bundle extractor (projection + optional sanitize)
// ---------------------------------------------------------------------------

#[derive(Debug, Clone)]
pub struct DesktopRowBundle {
    pub at_probe_status_code: String,
    pub promotion_status: String,
    pub promotion_state: String,
    pub has_team_trial: bool,
    pub team_trial_eligible: bool,
    pub team_trial_state: String,
    pub payment_qualification_display: String,
    pub payment_qualification_state: String,
    pub imported_status: String,
    pub paypal_amount: String,
    pub identity_subset: Map<String, Value>,
    pub sanitized_session: Option<Value>,
}

#[inline]
fn is_py_truthy(v: &Value) -> bool {
    match v {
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

fn desktop_truthy(value: Option<&Value>) -> bool {
    let Some(v) = value else {
        return false;
    };
    if let Value::Bool(b) = v {
        return *b;
    }
    let text = trim_py_whitespace(&py_str_or_empty(v)).to_lowercase();
    matches!(text.as_str(), "1" | "true" | "yes" | "on")
}

fn imported_status(map: &Map<String, Value>) -> String {
    let mut imported: Vec<&'static str> = Vec::with_capacity(2);
    for (key, label) in [("cpa_import", "CPA"), ("sub2api_import", "SUB2")] {
        if let Some(Value::Object(obj)) = map.get(key)
            && desktop_truthy(obj.get("ok"))
        {
            imported.push(label);
        }
    }
    if imported.is_empty() {
        String::new()
    } else {
        format!("已导入{}", imported.join("/"))
    }
}

/// Exact equivalent of `f"{Decimal(raw_amount) / Decimal('100'):.2f}"` with
/// Python's default ROUND_HALF_EVEN rounding; returns `raw_amount` on invalid decimals.
fn format_cents_decimal(raw_amount: &str) -> String {
    let s = trim_py_whitespace(raw_amount);
    if s.is_empty() {
        return String::new();
    }
    let bytes = s.as_bytes();
    let mut idx = 0usize;
    let mut negative = false;
    if bytes[idx] == b'-' {
        negative = true;
        idx += 1;
    } else if bytes[idx] == b'+' {
        idx += 1;
    }
    if idx >= bytes.len() {
        return raw_amount.to_string();
    }
    let mut digits: Vec<u8> = Vec::with_capacity(bytes.len());
    let mut seen_dot = false;
    let mut frac_digits: i32 = 0;
    let mut exp_start: Option<usize> = None;
    while idx < bytes.len() {
        let b = bytes[idx];
        if b.is_ascii_digit() {
            digits.push(b - b'0');
            if seen_dot {
                frac_digits += 1;
            }
        } else if b == b'.' && !seen_dot {
            seen_dot = true;
        } else if b == b'e' || b == b'E' {
            exp_start = Some(idx + 1);
            break;
        } else {
            return raw_amount.to_string();
        }
        idx += 1;
    }
    if digits.is_empty() {
        return raw_amount.to_string();
    }
    let mut exp_val: i32 = 0;
    if let Some(es) = exp_start {
        let Ok(parsed_exp) = s[es..].parse::<i32>() else {
            return raw_amount.to_string();
        };
        exp_val = parsed_exp;
    }
    // We are dividing by 100 (= 10^-2) and want 2 fractional digits -> net shift
    // relative to the 2-decimal-place fixed-point integer is `exp_val - frac_digits`.
    // Wait: `value = digits * 10^(exp_val - frac_digits)`.
    // `value / 100 = digits * 10^(exp_val - frac_digits - 2)`.
    // To format with 2 decimal places (`* 100`), the scaled hundredths integer is
    // `digits * 10^(exp_val - frac_digits)`!!
    let shift = exp_val - frac_digits;
    // Strip leading zeros
    let first_nz = digits.iter().position(|&d| d != 0);
    let mut sig: Vec<u8> = match first_nz {
        None => {
            return if negative {
                "-0.00".to_string()
            } else {
                "0.00".to_string()
            };
        }
        Some(pos) => digits[pos..].to_vec(),
    };
    if shift > 0 {
        if shift > 64 {
            return raw_amount.to_string();
        }
        sig.resize(sig.len() + shift as usize, 0);
    } else if shift < 0 {
        let drop_cnt = (-shift) as usize;
        if drop_cnt > sig.len() {
            // Value < 0.005 (unless drop_cnt == sig.len() + 1 and digit == 5? No, < 0.005)
            return if negative {
                "-0.00".to_string()
            } else {
                "0.00".to_string()
            };
        }
        let keep = sig.len() - drop_cnt;
        let round_digit = sig[keep];
        let tail_nonzero = sig[keep + 1..].iter().any(|&d| d != 0);
        sig.truncate(keep);
        let round_up = if round_digit > 5 {
            true
        } else if round_digit < 5 {
            false
        } else if tail_nonzero {
            true
        } else {
            // Exact half: round to even
            sig.last().copied().unwrap_or(0) % 2 == 1
        };
        if round_up {
            let mut carry = 1u8;
            for d in sig.iter_mut().rev() {
                let sum = *d + carry;
                if sum >= 10 {
                    *d = 0;
                    carry = 1;
                } else {
                    *d = sum;
                    carry = 0;
                    break;
                }
            }
            if carry > 0 {
                sig.insert(0, 1);
            }
        }
    }
    if sig.is_empty() || sig.iter().all(|&d| d == 0) {
        return if negative {
            "-0.00".to_string()
        } else {
            "0.00".to_string()
        };
    }
    while sig.len() < 3 {
        sig.insert(0, 0);
    }
    let split = sig.len() - 2;
    let mut out = String::with_capacity(sig.len() + 2);
    if negative {
        out.push('-');
    }
    for &d in &sig[..split] {
        out.push((b'0' + d) as char);
    }
    out.push('.');
    for &d in &sig[split..] {
        out.push((b'0' + d) as char);
    }
    out
}

fn paypal_amount(map: &Map<String, Value>) -> String {
    let Some(Value::Object(paypal)) = map.get("paypal") else {
        return String::new();
    };
    let currency = trim_py_whitespace(
        &paypal
            .get("currency")
            .map(py_str_or_empty)
            .unwrap_or_default(),
    )
    .to_uppercase();
    let mut raw_amount = String::new();
    for key in ["amount_due", "due", "expected_amount"] {
        if let Some(v) = paypal.get(key) {
            let owned = py_str_or_empty(v);
            let cand = trim_py_whitespace(&owned);
            if !cand.is_empty() {
                raw_amount = cand.to_string();
                break;
            }
        }
    }
    if raw_amount.is_empty() {
        return String::new();
    }
    let text = format_cents_decimal(&raw_amount);
    if currency.is_empty() {
        text
    } else {
        format!("{text} {currency}")
    }
}

fn extract_one_desktop_bundle(
    raw: &str,
    include_session: bool,
    policy: &CompiledPolicy,
) -> DesktopRowBundle {
    let parsed = serde_json::from_str::<Value>(raw).unwrap_or_else(|_| Value::Object(Map::new()));
    let empty_map = Map::new();
    let map = parsed.as_object().unwrap_or(&empty_map);

    let at_probe_status_code = access_token_probe_status_code(&parsed);

    let promo_obj = map.get("promotion").and_then(|v| v.as_object());
    let raw_promo_status = map
        .get("promotion_status")
        .filter(|v| is_py_truthy(v))
        .or_else(|| {
            promo_obj
                .and_then(|p| p.get("status"))
                .filter(|v| is_py_truthy(v))
        })
        .map(py_str_or_empty)
        .unwrap_or_default();
    let promo_status_trimmed = trim_py_whitespace(&raw_promo_status);
    let promotion_status = match promo_status_trimmed.split_once("｜可支付:") {
        Some((left, _)) => trim_py_whitespace(left).to_string(),
        None => promo_status_trimmed.to_string(),
    };
    let raw_promo_state = map
        .get("promotion_state")
        .filter(|v| is_py_truthy(v))
        .or_else(|| {
            promo_obj
                .and_then(|p| p.get("state"))
                .filter(|v| is_py_truthy(v))
        })
        .map(py_str_or_empty)
        .unwrap_or_default();
    let promotion_state = trim_py_whitespace(&raw_promo_state).to_string();

    let promo_last = promo_obj
        .and_then(|p| p.get("last_result"))
        .and_then(|v| v.as_object());
    let (has_team_trial, team_trial_eligible, team_trial_state) = if let Some(last) = promo_last {
        let has_key = last.contains_key("team_trial_eligible")
            || last.get("team_trial_state").is_some_and(is_py_truthy);
        if has_key {
            let eligible = last.get("team_trial_eligible").is_some_and(is_py_truthy);
            let state = last
                .get("team_trial_state")
                .filter(|v| is_py_truthy(v))
                .map(py_str_or_empty)
                .unwrap_or_default();
            (true, eligible, state)
        } else {
            (false, false, String::new())
        }
    } else {
        (false, false, String::new())
    };

    let qual_obj = map.get("payment_qualification").and_then(|v| v.as_object());
    let qual_status = qual_obj
        .and_then(|q| q.get("status"))
        .map(py_str_or_empty)
        .map(|s| trim_py_whitespace(&s).to_string())
        .unwrap_or_default();
    let qual_state = qual_obj
        .and_then(|q| q.get("state"))
        .map(py_str_or_empty)
        .map(|s| trim_py_whitespace(&s).to_string())
        .unwrap_or_default();
    let qual_last_status = qual_obj
        .and_then(|q| q.get("last_conclusive"))
        .and_then(|v| v.as_object())
        .and_then(|l| l.get("status"))
        .map(py_str_or_empty)
        .map(|s| trim_py_whitespace(&s).to_string())
        .unwrap_or_default();
    let payment_qualification_display = if !qual_status.is_empty()
        && qual_state != "eligible"
        && qual_state != "ineligible"
        && !qual_last_status.is_empty()
    {
        format!("{qual_status}（上次：{qual_last_status}）")
    } else {
        qual_status
    };

    let imported = imported_status(map);
    let paypal = paypal_amount(map);

    let mut identity_subset = Map::new();
    for key in [
        "identity_context",
        "auth_fingerprint_profile",
        "fingerprint_key",
        "device_id",
        "auth_session_logging_id",
    ] {
        if let Some(val) = map.get(key)
            && !val.is_null()
        {
            identity_subset.insert(key.to_string(), val.clone());
        }
    }

    let sanitized_session = if include_session {
        Some(sanitize_value(parsed, "", "", policy))
    } else {
        None
    };

    DesktopRowBundle {
        at_probe_status_code,
        promotion_status,
        promotion_state,
        has_team_trial,
        team_trial_eligible,
        team_trial_state,
        payment_qualification_display,
        payment_qualification_state: qual_state,
        imported_status: imported,
        paypal_amount: paypal,
        identity_subset,
        sanitized_session,
    }
}

/// Single-pass batched extractor for desktop account rows: parses each `raw_json`
/// once across worker threads and returns projected UI fields + optional sanitized session.
pub fn _extract_desktop_row_bundle_batch(
    raw_jsons: &[String],
    include_session: bool,
) -> Result<Vec<DesktopRowBundle>, String> {
    let policy = compiled_policy()?;
    let workers = worker_count(raw_jsons.len());
    if workers <= 1 {
        return Ok(raw_jsons
            .iter()
            .map(|raw| extract_one_desktop_bundle(raw, include_session, policy))
            .collect());
    }
    let chunk_size = raw_jsons.len().div_ceil(workers);
    let chunks: Vec<Vec<DesktopRowBundle>> = thread::scope(|scope| {
        let handles: Vec<_> = raw_jsons
            .chunks(chunk_size)
            .map(|chunk| {
                scope.spawn(move || {
                    chunk
                        .iter()
                        .map(|raw| extract_one_desktop_bundle(raw, include_session, policy))
                        .collect::<Vec<_>>()
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().expect("desktop bundle worker panicked"))
            .collect()
    });
    let mut out = Vec::with_capacity(raw_jsons.len());
    for mut part in chunks {
        out.append(&mut part);
    }
    Ok(out)
}

fn nested_value<'a>(data: &'a Value, keys: &[&str]) -> Option<&'a Value> {
    let mut cur = data;
    for key in keys {
        cur = cur.as_object()?.get(*key)?;
    }
    Some(cur)
}

fn numeric_timestamp(value: Option<&Value>) -> f64 {
    let Some(v) = value else {
        return 0.0;
    };
    match v {
        Value::Null => 0.0,
        Value::Bool(b) => {
            if *b {
                1.0
            } else {
                0.0
            }
        }
        Value::Number(n) => n.as_f64().filter(|f| !f.is_nan()).unwrap_or(0.0),
        Value::String(s) => {
            let trimmed = trim_py_whitespace(s);
            if trimmed.is_empty() {
                0.0
            } else {
                trimmed
                    .parse::<f64>()
                    .ok()
                    .filter(|f| !f.is_nan())
                    .unwrap_or(0.0)
            }
        }
        _ => 0.0,
    }
}

fn access_token_probe_status_code(data: &Value) -> String {
    #[allow(clippy::type_complexity)]
    const SOURCES: [(&[&str], &[&str], &[&str], i32); 4] = [
        (
            &["account_scan", "token_probe"],
            &["account_scan_updated_at"],
            &["account_scan", "updated_at"],
            4,
        ),
        (&["token_probe"], &["token_probe", "updated_at"], &[], 3),
        (
            &["scan", "token_probe"],
            &["scan_updated_at"],
            &["scan", "updated_at"],
            2,
        ),
        (
            &["quota", "last_result"],
            &["quota_updated_at"],
            &["quota", "updated_at"],
            1,
        ),
    ];
    let mut best: Option<(f64, i32, String)> = None;
    for (probe_path, primary_time_path, fallback_time_path, priority) in SOURCES {
        let Some(probe_val) = nested_value(data, probe_path) else {
            continue;
        };
        let Some(probe) = probe_val.as_object() else {
            continue;
        };
        let raw_code = py_str_or_empty(probe.get("status_code").unwrap_or(&Value::Null));
        let mut code = trim_py_whitespace(&raw_code).to_string();
        if code.is_empty() {
            let raw_status = py_str_or_empty(probe.get("status").unwrap_or(&Value::Null));
            if trim_py_whitespace(&raw_status).eq_ignore_ascii_case("token_invalid") {
                code = "401".to_string();
            }
        }
        if code.is_empty() {
            continue;
        }
        let mut timestamp = numeric_timestamp(nested_value(data, primary_time_path));
        if timestamp == 0.0 && !fallback_time_path.is_empty() {
            timestamp = numeric_timestamp(nested_value(data, fallback_time_path));
        }
        let better = match &best {
            None => true,
            Some((best_ts, best_prio, _)) => {
                timestamp > *best_ts || (timestamp == *best_ts && priority > *best_prio)
            }
        };
        if better {
            best = Some((timestamp, priority, code));
        }
    }
    best.map(|(_, _, code)| code).unwrap_or_default()
}

fn account_type_from_session(data: &Value) -> String {
    let Some(map) = data.as_object() else {
        return String::new();
    };
    let access_token = map.get("access_token").cloned().unwrap_or(Value::Null);
    if let Ok(token_type) = _jwt_account_type(access_token)
        && !token_type.is_empty()
    {
        return token_type;
    }
    let workspace = map.get("workspace_scan").filter(|v| v.is_object());
    let auth_session = map.get("auth_session").filter(|v| v.is_object());
    let candidates: [Option<&Value>; 8] = [
        map.get("account_type"),
        map.get("plan_type"),
        map.get("planType"),
        nested_value(data, &["account", "plan_type"]),
        nested_value(data, &["account", "planType"]),
        workspace.and_then(|w| w.as_object()?.get("account_type_after")),
        auth_session.and_then(|a| nested_value(a, &["account", "plan_type"])),
        auth_session.and_then(|a| nested_value(a, &["account", "planType"])),
    ];
    for candidate in candidates.into_iter().flatten() {
        let raw = py_str_or_empty(candidate);
        let normalized = normalize_account_type_str(&raw);
        if !normalized.is_empty() {
            return normalized.to_string();
        }
    }
    String::new()
}

fn read_one_session_file_state(path_text: &str) -> Option<SessionFileState> {
    let trimmed = trim_py_whitespace(path_text);
    if trimmed.is_empty() {
        return None;
    }
    let content = fs::read_to_string(trimmed).ok()?;
    let body = content.strip_prefix('\u{feff}').unwrap_or(&content);
    let data = serde_json::from_str::<Value>(body).ok()?;
    let map = data.as_object()?;
    let access_raw = py_str_or_empty(map.get("access_token").unwrap_or(&Value::Null));
    let has_access_token = !trim_py_whitespace(&access_raw).is_empty();

    let oauth_raw = py_str_or_empty(map.get("oauth_refresh_token").unwrap_or(&Value::Null));
    let oauth_trimmed = trim_py_whitespace(&oauth_raw);
    let legacy_raw = py_str_or_empty(map.get("refresh_token").unwrap_or(&Value::Null));
    let legacy_trimmed = trim_py_whitespace(&legacy_raw);
    let has_refresh_token = (!oauth_trimmed.is_empty()
        && _looks_codex_refresh_token(Value::String(oauth_trimmed.to_string())).unwrap_or(false))
        || _looks_codex_refresh_token(Value::String(legacy_trimmed.to_string())).unwrap_or(false);

    let at_probe_status_code = access_token_probe_status_code(&data);
    let account_type = account_type_from_session(&data);
    Some(SessionFileState {
        has_access_token,
        has_refresh_token,
        account_type,
        at_probe_status_code,
    })
}

/// Read and parse a batch of session JSON files in parallel across worker threads.
pub fn _batch_read_session_file_states(
    paths: &[String],
) -> Result<Vec<Option<SessionFileState>>, String> {
    let workers = worker_count(paths.len());
    if workers <= 1 {
        return Ok(paths
            .iter()
            .map(|p| read_one_session_file_state(p))
            .collect());
    }
    let chunk_size = paths.len().div_ceil(workers);
    let chunks: Vec<Vec<Option<SessionFileState>>> = thread::scope(|scope| {
        let handles: Vec<_> = paths
            .chunks(chunk_size)
            .map(|chunk| {
                scope.spawn(move || {
                    chunk
                        .iter()
                        .map(|p| read_one_session_file_state(p))
                        .collect::<Vec<_>>()
                })
            })
            .collect();
        handles
            .into_iter()
            .map(|h| h.join().expect("file-state worker panicked"))
            .collect()
    });
    let mut out = Vec::with_capacity(paths.len());
    for mut part in chunks {
        out.append(&mut part);
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// Whole-file mailbox pool parser (matches sms_tool/mailbox/parsers.py + desktop/read.py)
// ---------------------------------------------------------------------------

const KNOWN_EMAIL_DOMAINS: &[&str] = &[
    "hotmail.com",
    "outlook.com",
    "live.com",
    "msn.com",
    "gmail.com",
    "googlemail.com",
];

const PLACEHOLDER_MARKERS: &[&str] = &[
    "your_refresh",
    "your-refresh",
    "your_token",
    "your-token",
    "refresh_token_here",
    "refresh-token-here",
    "changeme",
    "change_me",
    "replace_me",
    "replaceme",
    "placeholder",
    "fill_me",
    "fillme",
    "dummy_token",
    "dummy-token",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedPoolLine {
    pub line_no: usize,
    pub raw_line: String,
    pub email: String,
    pub provider: String,
    pub token: String,
    pub client_id: String,
    pub password: String,
    pub login_password: String,
    pub refresh_token: String,
    pub access_token: String,
    pub client_secret: String,
    pub auth_mode: String,
    pub order_no: String,
    pub purchase_id: String,
    pub sender_name: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PoolParseEvent {
    Plain {
        line_no: usize,
        message: String,
    },
    Reject {
        label: &'static str,
        provider: &'static str,
        line_no: usize,
        reason: String,
        measured: usize,
    },
    Warn {
        label: &'static str,
        provider: &'static str,
        line_no: usize,
        reason: String,
    },
}

fn is_py_space_char(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}' | '\u{0085}')
}

/// Match Python `str.splitlines()` line boundaries.
fn py_splitlines(text: &str) -> Vec<&str> {
    if text.is_empty() {
        return Vec::new();
    }
    let mut lines = Vec::new();
    let bytes = text.as_bytes();
    let mut start = 0usize;
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'\n' {
            lines.push(&text[start..i]);
            i += 1;
            start = i;
        } else if b == b'\r' {
            lines.push(&text[start..i]);
            i += 1;
            if i < bytes.len() && bytes[i] == b'\n' {
                i += 1;
            }
            start = i;
        } else if matches!(b, 0x0b | 0x0c | 0x1c | 0x1d | 0x1e) {
            lines.push(&text[start..i]);
            i += 1;
            start = i;
        } else if b >= 0x80 {
            let ch = text[i..].chars().next().unwrap();
            let len = ch.len_utf8();
            if matches!(ch, '\u{0085}' | '\u{2028}' | '\u{2029}') {
                lines.push(&text[start..i]);
                i += len;
                start = i;
            } else {
                i += len;
            }
        } else {
            i += 1;
        }
    }
    if start < bytes.len() {
        lines.push(&text[start..]);
    }
    lines
}

fn matches_email_re(s: &str) -> bool {
    let Some((local, domain)) = s.split_once('@') else {
        return false;
    };
    if local.is_empty() || domain.len() < 3 || domain.contains('@') {
        return false;
    }
    if local.chars().any(is_py_space_char) || domain.chars().any(is_py_space_char) {
        return false;
    }
    let db = domain.as_bytes();
    (1..db.len() - 1).any(|idx| db[idx] == b'.')
}

fn looks_ms_client_id(value: &str) -> bool {
    let s = trim_py_whitespace(value);
    let b = s.as_bytes();
    if b.len() != 36 {
        return false;
    }
    for (idx, &ch) in b.iter().enumerate() {
        if matches!(idx, 8 | 13 | 18 | 23) {
            if ch != b'-' {
                return false;
            }
        } else if !ch.is_ascii_hexdigit() {
            return false;
        }
    }
    true
}

fn split_chatai_client_refresh<'a>(p2: &'a str, p3: &'a str) -> (&'a str, &'a str) {
    let a = trim_py_whitespace(p2);
    let b = trim_py_whitespace(p3);
    if looks_ms_client_id(a) {
        return (a, b);
    }
    if looks_ms_client_id(b) {
        return (b, a);
    }
    (a, b)
}

fn normalize_mailbox_email(raw: &str, line_no: usize, events: &mut Vec<PoolParseEvent>) -> String {
    let value = trim_py_whitespace(raw).trim_start_matches('\u{feff}');
    if let Some((local, suffix)) = value.split_once("@+") {
        let suffix_lower = suffix.to_lowercase();
        for &domain in KNOWN_EMAIL_DOMAINS {
            if suffix_lower.ends_with(domain) && suffix.len() > domain.len() {
                let alias_len = suffix.len() - domain.len();
                if suffix.is_char_boundary(alias_len) {
                    let alias = &suffix[..alias_len];
                    let repaired = format!("{local}+{alias}@{domain}");
                    if matches_email_re(&repaired) {
                        let lower = repaired.to_lowercase();
                        events.push(PoolParseEvent::Plain {
                            line_no,
                            message: format!(
                                "[!] Repaired malformed mailbox email: {value} -> {lower}"
                            ),
                        });
                        return lower;
                    }
                }
            }
        }
    }
    if matches_email_re(value)
        && let Some((_, domain)) = value.rsplit_once('@')
        && !domain.starts_with('+')
    {
        return value.to_lowercase();
    }
    String::new()
}

fn refresh_token_finding(value: &str, provider: &str) -> (&'static str, String) {
    let token = trim_py_whitespace(value);
    if token.is_empty() {
        return ("", String::new());
    }
    let bytes = token.as_bytes();
    if bytes.len() >= 2
        && matches!(bytes[0], b'<' | b'[' | b'{')
        && matches!(bytes[bytes.len() - 1], b'>' | b']' | b'}')
    {
        return ("reject", "wrapped in template brackets".to_string());
    }
    let lowered = token.to_lowercase();
    for &marker in PLACEHOLDER_MARKERS {
        if lowered.contains(marker) {
            return ("reject", format!("contains placeholder marker '{marker}'"));
        }
    }
    let mut distinct: [Option<char>; 3] = [None, None, None];
    let mut distinct_count = 0usize;
    for ch in token.chars() {
        if !distinct[..distinct_count].contains(&Some(ch)) {
            if distinct_count == 2 {
                distinct_count = 3;
                break;
            }
            distinct[distinct_count] = Some(ch);
            distinct_count += 1;
        }
    }
    if distinct_count <= 2 {
        return ("reject", "repeated-character filler".to_string());
    }
    let provider_norm = trim_py_whitespace(provider).to_lowercase();
    let floor = match provider_norm.as_str() {
        "microsoft" => 100usize,
        "google" => 40usize,
        _ => 20usize,
    };
    let token_len = token.chars().count();
    if token_len < floor {
        let label = if provider.is_empty() {
            "known"
        } else {
            provider
        };
        return (
            "warn",
            format!("length {token_len} is below the {label} floor of {floor}"),
        );
    }
    ("", String::new())
}

fn screen_refresh_token<'a>(
    value: &'a str,
    provider: &'static str,
    line_no: usize,
    label: &'static str,
    events: &mut Vec<PoolParseEvent>,
) -> Option<&'a str> {
    let (severity, reason) = refresh_token_finding(value, provider);
    if severity == "reject" {
        let measured = trim_py_whitespace(value).chars().count();
        events.push(PoolParseEvent::Reject {
            label,
            provider,
            line_no,
            reason,
            measured,
        });
        return None;
    }
    if severity == "warn" {
        events.push(PoolParseEvent::Warn {
            label,
            provider,
            line_no,
            reason,
        });
    }
    Some(value)
}

fn starts_with_http_scheme(url: &str) -> bool {
    (url.len() >= 7 && url[..7].eq_ignore_ascii_case("http://"))
        || (url.len() >= 8 && url[..8].eq_ignore_ascii_case("https://"))
}

fn valid_mailbox_url(value: &str) -> bool {
    let trimmed = trim_py_whitespace(value);
    let rest = if trimmed.len() >= 7 && trimmed[..7].eq_ignore_ascii_case("http://") {
        &trimmed[7..]
    } else if trimmed.len() >= 8 && trimmed[..8].eq_ignore_ascii_case("https://") {
        &trimmed[8..]
    } else {
        return false;
    };
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let authority = &rest[..end];
    let hostport = match authority.rsplit_once('@') {
        Some((_, after)) => after,
        None => authority,
    };
    if let Some(after_bracket) = hostport.strip_prefix('[') {
        after_bracket.find(']').is_some_and(|close| close > 0)
    } else {
        let host = match hostport.split_once(':') {
            Some((h, _)) => h,
            None => hostport,
        };
        !host.is_empty()
    }
}

fn split_icloud_url_line(line: &str) -> Option<(String, String)> {
    let text = trim_py_whitespace(line).trim_start_matches('\u{feff}');
    for delim in ["----", "---"] {
        if !text.contains(delim) {
            continue;
        }
        let mut iter = text.split(delim);
        let first = trim_py_whitespace(iter.next()?);
        let second = trim_py_whitespace(iter.next()?);
        if starts_with_http_scheme(second) {
            return Some((first.to_lowercase(), second.to_string()));
        }
    }
    None
}

fn is_icloud_url_line(line: &str) -> Option<(String, String)> {
    let (email, url) = split_icloud_url_line(line)?;
    if email.is_empty() || url.is_empty() {
        return None;
    }
    let (_, domain) = email.rsplit_once('@')?;
    let domain_lower = domain.to_lowercase();
    if matches!(domain_lower.as_str(), "icloud.com" | "me.com" | "mac.com")
        && valid_mailbox_url(&url)
    {
        Some((email, url))
    } else {
        None
    }
}

fn starts_with_ascii_ci(s: &str, prefix: &str) -> bool {
    s.len() >= prefix.len()
        && s.is_char_boundary(prefix.len())
        && s[..prefix.len()].eq_ignore_ascii_case(prefix)
}

fn ends_with_ascii_ci(s: &str, suffix: &str) -> bool {
    s.len() >= suffix.len()
        && s.is_char_boundary(s.len() - suffix.len())
        && s[s.len() - suffix.len()..].eq_ignore_ascii_case(suffix)
}

fn make_pool_line(line_no: usize, raw_line: &str, email: String, provider: &str) -> ParsedPoolLine {
    ParsedPoolLine {
        line_no,
        raw_line: raw_line.to_string(),
        email,
        provider: provider.to_string(),
        token: String::new(),
        client_id: String::new(),
        password: String::new(),
        login_password: String::new(),
        refresh_token: String::new(),
        access_token: String::new(),
        client_secret: String::new(),
        auth_mode: String::new(),
        order_no: String::new(),
        purchase_id: String::new(),
        sender_name: String::new(),
    }
}

fn parse_one_pool_line(
    line_no: usize,
    raw_line: &str,
    source_path: &str,
    events: &mut Vec<PoolParseEvent>,
) -> Option<ParsedPoolLine> {
    let line = trim_py_whitespace(raw_line).trim_start_matches('\u{feff}');
    if line.is_empty() || line.starts_with('#') {
        return None;
    }

    // 1. remail://
    if starts_with_ascii_ci(line, "remail://") {
        let payload = match line.split_once("://") {
            Some((_, rest)) => trim_py_whitespace(rest),
            None => line,
        };
        let parts: Vec<&str> = payload.splitn(4, "---").map(trim_py_whitespace).collect();
        let email = normalize_mailbox_email(parts.first().copied().unwrap_or(""), line_no, events);
        let service_token = parts.get(1).copied().unwrap_or("");
        let order_no = parts.get(2).copied().unwrap_or("");
        let purchase_id = parts.get(3).copied().unwrap_or("");
        if email.is_empty() || service_token.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed ReMail mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let mut row = make_pool_line(line_no, raw_line, email, "remail");
        row.token = service_token.to_string();
        row.order_no = order_no.to_string();
        row.purchase_id = purchase_id.to_string();
        return Some(row);
    }

    // 2. smailr://
    if starts_with_ascii_ci(line, "smailr://") {
        let payload = match line.split_once("://") {
            Some((_, rest)) => trim_py_whitespace(rest),
            None => line,
        };
        let parts: Vec<&str> = payload.splitn(2, "---").map(trim_py_whitespace).collect();
        let email = normalize_mailbox_email(parts.first().copied().unwrap_or(""), line_no, events);
        let mailbox_id = parts.get(1).copied().unwrap_or("");
        if email.is_empty() || mailbox_id.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed Smailr mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let mut row = make_pool_line(line_no, raw_line, email, "smailr");
        row.token = mailbox_id.to_string();
        return Some(row);
    }

    // 3. icloud_url
    if let Some((raw_email, url)) = is_icloud_url_line(line) {
        let email = normalize_mailbox_email(&raw_email, line_no, events);
        if email.is_empty() || url.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed iCloud OTP URL line {source_path}:{line_no}"),
            });
            return None;
        }
        let mut row = make_pool_line(line_no, raw_line, email, "icloud_url");
        row.token = url;
        row.auth_mode = "otp_url".to_string();
        return Some(row);
    }

    // 4. cfworker
    if starts_with_ascii_ci(line, "cfworker://")
        || ends_with_ascii_ci(line, "@edu.liziai.cloud")
        || ends_with_ascii_ci(line, "@liziai.cloud")
    {
        let raw_email = match line.split_once("://") {
            Some((_, rest)) => trim_py_whitespace(rest),
            None => line,
        };
        let email = normalize_mailbox_email(raw_email, line_no, events);
        if email.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed CFWorker email {source_path}:{line_no}"),
            });
            return None;
        }
        return Some(make_pool_line(line_no, raw_line, email, "cfworker"));
    }

    // 5. gmail://
    if starts_with_ascii_ci(line, "gmail://") {
        let payload = match line.split_once("://") {
            Some((_, rest)) => trim_py_whitespace(rest),
            None => line,
        };
        if payload.contains("----") {
            let parts: Vec<&str> = payload.split("----").map(trim_py_whitespace).collect();
            let email =
                normalize_mailbox_email(parts.first().copied().unwrap_or(""), line_no, events);
            if email.is_empty() {
                events.push(PoolParseEvent::Plain {
                    line_no,
                    message: format!("[!] Skip malformed Gmail email {source_path}:{line_no}"),
                });
                return None;
            }
            if parts.len() >= 4 {
                let client_id = parts[1];
                let client_secret = parts[2];
                let refresh_token = parts[3];
                let access_token = parts.get(4).copied().unwrap_or("");
                if client_id.is_empty() || client_secret.is_empty() || refresh_token.is_empty() {
                    events.push(PoolParseEvent::Plain {
                        line_no,
                        message: format!(
                            "[!] Skip malformed Gmail OAuth mailbox line {source_path}:{line_no}"
                        ),
                    });
                    return None;
                }
                let refresh_token = screen_refresh_token(
                    refresh_token,
                    "google",
                    line_no,
                    "Gmail OAuth mailbox line",
                    events,
                )?;
                let mut row = make_pool_line(line_no, raw_line, email, "gmail");
                row.refresh_token = refresh_token.to_string();
                row.access_token = access_token.to_string();
                row.token = client_id.to_string();
                row.client_id = client_id.to_string();
                row.client_secret = client_secret.to_string();
                row.auth_mode = "oauth_refresh".to_string();
                return Some(row);
            }
            if parts.len() == 3 {
                let login_password = parts[1];
                let app_password = parts[2];
                if app_password.is_empty() {
                    events.push(PoolParseEvent::Plain {
                        line_no,
                        message: format!(
                            "[!] Skip malformed Gmail app-password mailbox line {source_path}:{line_no}"
                        ),
                    });
                    return None;
                }
                let mut row = make_pool_line(line_no, raw_line, email, "gmail");
                row.password = app_password.to_string();
                row.login_password = login_password.to_string();
                row.auth_mode = "app_password".to_string();
                return Some(row);
            }
            if parts.len() == 2 {
                let app_password = parts[1];
                if app_password.is_empty() {
                    events.push(PoolParseEvent::Plain {
                        line_no,
                        message: format!(
                            "[!] Skip malformed Gmail app-password mailbox line {source_path}:{line_no}"
                        ),
                    });
                    return None;
                }
                let mut row = make_pool_line(line_no, raw_line, email, "gmail");
                row.password = app_password.to_string();
                row.auth_mode = "app_password".to_string();
                return Some(row);
            }
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed Gmail mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let parts: Vec<&str> = payload.split("---").map(trim_py_whitespace).collect();
        if parts.len() < 2 {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed Gmail mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let email = normalize_mailbox_email(parts[0], line_no, events);
        let app_password = parts[1];
        let sender_name = parts.get(2).copied().unwrap_or("");
        if email.is_empty() || app_password.is_empty() {
            if email.is_empty() {
                events.push(PoolParseEvent::Plain {
                    line_no,
                    message: format!("[!] Skip malformed Gmail email {source_path}:{line_no}"),
                });
            }
            return None;
        }
        let mut row = make_pool_line(line_no, raw_line, email, "gmail");
        row.password = app_password.to_string();
        row.auth_mode = "app_password".to_string();
        row.sender_name = sender_name.to_string();
        return Some(row);
    }

    // 6. chatai (`----`)
    if line.contains("----") {
        let parts: Vec<&str> = line.splitn(4, "----").collect();
        if parts.len() < 4 {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed chatai line {source_path}:{line_no}"),
            });
            return None;
        }
        let email = normalize_mailbox_email(trim_py_whitespace(parts[0]), line_no, events);
        let password = trim_py_whitespace(parts[1]);
        let (client_id, refresh_token) = split_chatai_client_refresh(parts[2], parts[3]);
        if email.is_empty() || refresh_token.is_empty() {
            if email.is_empty() {
                events.push(PoolParseEvent::Plain {
                    line_no,
                    message: format!("[!] Skip malformed chatai email {source_path}:{line_no}"),
                });
            }
            return None;
        }
        let refresh_token =
            screen_refresh_token(refresh_token, "microsoft", line_no, "chatai line", events)?;
        let mut row = make_pool_line(line_no, raw_line, email, "chatai");
        row.password = password.to_string();
        row.refresh_token = refresh_token.to_string();
        row.token = client_id.to_string();
        row.client_id = client_id.to_string();
        return Some(row);
    }

    // 7. graph (`---`)
    let parts: Vec<&str> = line.splitn(5, "---").collect();
    if parts.len() < 3 {
        events.push(PoolParseEvent::Plain {
            line_no,
            message: format!("[!] Skip malformed mailbox line {source_path}:{line_no}"),
        });
        return None;
    }
    let email = normalize_mailbox_email(trim_py_whitespace(parts[0]), line_no, events);
    let password = trim_py_whitespace(parts[1]);
    let refresh_token = trim_py_whitespace(parts[2]);
    let access_token = parts.get(3).map(|s| trim_py_whitespace(s)).unwrap_or("");
    if email.is_empty() || refresh_token.is_empty() {
        if email.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed mailbox email {source_path}:{line_no}"),
            });
        }
        return None;
    }
    let refresh_token =
        screen_refresh_token(refresh_token, "microsoft", line_no, "mailbox line", events)?;
    let mut row = make_pool_line(line_no, raw_line, email, "graph");
    row.password = password.to_string();
    row.refresh_token = refresh_token.to_string();
    row.access_token = access_token.to_string();
    Some(row)
}

/// Parse an entire mailbox-pool file's text in a single native pass.
pub fn _parse_mailbox_pool_text(
    text: &str,
    source_path: &str,
) -> (Vec<ParsedPoolLine>, Vec<PoolParseEvent>) {
    let raw_lines = py_splitlines(text);
    let mut rows = Vec::with_capacity(raw_lines.len());
    let mut events = Vec::new();
    for (idx, raw) in raw_lines.into_iter().enumerate() {
        let line_no = idx + 1;
        let line = trim_py_whitespace(raw).trim_start_matches('\u{feff}');
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(parsed) = parse_one_pool_line(line_no, line, source_path, &mut events) {
            rows.push(parsed);
        }
    }
    (rows, events)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn sanitizes_batch_and_preserves_safe_paths() {
        let inputs = vec![
            r#"{"access_token":"secret_at","token_count":3,"proxy_affinity":{"session_id":"sid123"},"other":{"session_id":"dropme"},"note":"Bearer abc123"}"#.to_string(),
            "{bad json".to_string(),
        ];
        let out = _sanitize_raw_json_batch(&inputs).expect("batch");
        assert_eq!(
            out[0],
            json!({
                "access_token": "[REDACTED]",
                "token_count": 3,
                "proxy_affinity": {"session_id": "sid123"},
                "other": {"session_id": "[REDACTED]"},
                "note": "Bearer [REDACTED]"
            })
        );
        assert_eq!(out[1], json!({}));
    }

    #[test]
    fn picks_newest_probe_status_code_with_priority_tiebreak() {
        let data = json!({
            "account_scan": {"token_probe": {"status_code": 401}, "updated_at": 100},
            "quota": {"last_result": {"status_code": 200}, "updated_at": 200}
        });
        assert_eq!(access_token_probe_status_code(&data), "200");

        let tie = json!({
            "account_scan": {"token_probe": {"status": "token_invalid"}, "updated_at": 200},
            "quota": {"last_result": {"status_code": 200}, "updated_at": 200}
        });
        assert_eq!(access_token_probe_status_code(&tie), "401");
    }

    #[test]
    fn parses_mixed_mailbox_pool_text() {
        let long_ms_rt = "M.C500_BAY.0.U.-".to_string() + &"AbCdEf1234".repeat(10);
        let text = format!(
            "# comment\n\n\
             alice@outlook.com----pw1----{long_ms_rt}----12345678-1234-1234-1234-123456789abc\n\
             bob@icloud.com----https://icloud-api.top/read/tok1----extra----2fa\n\
             remail://carol@example.com---svc_tok---ord1---pid1\n\
             smailr://dave@example.com---mbx_42\n\
             cfworker://eve@example.com\n\
             gmail://frank@gmail.com----cid----csec----1//0gAbCdEfGhIjKlMnOpQrStUvWxYz0123456789abcd\n\
             grace@hotmail.com---pw2---<YOUR_REFRESH_TOKEN>\n"
        );
        let (rows, events) = _parse_mailbox_pool_text(&text, "pool.txt");
        assert_eq!(rows.len(), 6);
        assert_eq!(rows[0].provider, "chatai");
        assert_eq!(rows[0].client_id, "12345678-1234-1234-1234-123456789abc");
        assert_eq!(rows[1].provider, "icloud_url");
        assert_eq!(rows[1].token, "https://icloud-api.top/read/tok1");
        assert_eq!(rows[2].provider, "remail");
        assert_eq!(rows[3].provider, "smailr");
        assert_eq!(rows[4].provider, "cfworker");
        assert_eq!(rows[5].provider, "gmail");
        assert_eq!(rows[5].auth_mode, "oauth_refresh");
        assert_eq!(events.len(), 1);
        assert!(matches!(events[0], PoolParseEvent::Reject { .. }));
    }

    #[test]
    fn extracts_desktop_row_bundle_in_single_pass() {
        let raw = r#"{
            "access_token": "secret_tok",
            "account_scan": {"token_probe": {"status_code": 200}, "updated_at": 1700000000},
            "promotion": {"status": "可领Plus｜可支付:card", "state": "eligible", "last_result": {"team_trial_eligible": true, "team_trial_state": "ready"}},
            "payment_qualification": {"status": "超时", "state": "error", "last_conclusive": {"status": "可用"}},
            "cpa_import": {"ok": true},
            "sub2api_import": {"ok": "yes"},
            "paypal": {"amount_due": "2000", "currency": "usd"},
            "device_id": "dev-1"
        }"#;
        let out = _extract_desktop_row_bundle_batch(&[raw.to_string()], true).expect("ok");
        assert_eq!(out.len(), 1);
        let b = &out[0];
        assert_eq!(b.at_probe_status_code, "200");
        assert_eq!(b.promotion_status, "可领Plus");
        assert_eq!(b.promotion_state, "eligible");
        assert!(b.has_team_trial && b.team_trial_eligible);
        assert_eq!(b.team_trial_state, "ready");
        assert_eq!(b.payment_qualification_display, "超时（上次：可用）");
        assert_eq!(b.imported_status, "已导入CPA/SUB2");
        assert_eq!(b.paypal_amount, "20.00 USD");
        assert_eq!(b.identity_subset.get("device_id"), Some(&json!("dev-1")));
        let sess = b.sanitized_session.as_ref().expect("sanitized");
        assert_eq!(sess.get("access_token"), Some(&json!("[REDACTED]")));
    }
}
