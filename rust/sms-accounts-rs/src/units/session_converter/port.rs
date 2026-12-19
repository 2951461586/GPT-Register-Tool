//! Rust port of pure JSON/JWT helpers in `sms_tool/session/converter.py`.

#![forbid(unsafe_code)]

use base64::Engine as _;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use serde_json::{Map, Value};
use sms_py_common::jwt::py_urlsafe_b64decode_ascii as decode_urlsafe_b64;
use sms_py_common::pytext::py_trim;

const AXONHUB_PLACEHOLDER_REFRESH_TOKEN: &str = "__missing_refresh_token__";
const API_BASE_AUTH: &str = "https://api.openai.com/auth";
const API_BASE_PROFILE: &str = "https://api.openai.com/profile";

fn is_tagged_non_dict(map: &Map<String, Value>) -> bool {
    map.len() == 1
        && map.keys().next().is_some_and(|k| {
            matches!(
                k.as_str(),
                "$num" | "$int" | "$tuple" | "$set" | "$bytes" | "$dict"
            )
        })
}

fn is_plain_dict(v: &Value) -> bool {
    matches!(v, Value::Object(m) if !is_tagged_non_dict(m))
}

fn is_py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => {
            n.as_i64().is_none_or(|i| i != 0)
                && n.as_u64().is_none_or(|u| u != 0)
                && n.as_f64().is_none_or(|f| f != 0.0)
        }
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(m) => {
            if m.len() == 1
                && let Some(Value::String(tag)) = m.get("$num")
            {
                return tag != "-0";
            }
            if m.len() == 1
                && let Some(Value::Array(items)) = m
                    .get("$tuple")
                    .or_else(|| m.get("$set"))
                    .or_else(|| m.get("$bytes"))
            {
                return !items.is_empty();
            }
            !m.is_empty()
        }
    }
}

fn py_scalar_str(v: &Value) -> Option<String> {
    match v {
        Value::Null => None,
        Value::Bool(true) => Some("True".to_string()),
        Value::Bool(false) => Some("False".to_string()),
        Value::Number(n) => Some(n.to_string()),
        Value::String(s) => Some(s.clone()),
        Value::Array(_) => None,
        Value::Object(m) => {
            if m.len() == 1 {
                if let Some(Value::String(tag)) = m.get("$num") {
                    return Some(match tag.as_str() {
                        "NaN" => "nan".to_string(),
                        "Infinity" => "inf".to_string(),
                        "-Infinity" => "-inf".to_string(),
                        "-0" => "-0.0".to_string(),
                        other => other.to_string(),
                    });
                }
                if let Some(Value::String(i)) = m.get("$int") {
                    return Some(i.clone());
                }
            }
            None
        }
    }
}

pub fn parse_jwt_payload(token: serde_json::Value) -> Result<serde_json::Value, String> {
    if !is_py_truthy(&token) {
        return Ok(Value::Object(Map::new()));
    }
    let Value::String(text) = &token else {
        return Ok(Value::Object(Map::new()));
    };
    let mut split = text.split('.');
    let _header = split.next();
    let Some(payload_b64) = split.next() else {
        return Ok(Value::Object(Map::new()));
    };
    let Some(raw_bytes) = decode_urlsafe_b64(payload_b64) else {
        return Ok(Value::Object(Map::new()));
    };
    let Ok(json_str) = std::str::from_utf8(&raw_bytes) else {
        return Ok(Value::Object(Map::new()));
    };
    match serde_json::from_str::<Value>(json_str) {
        Ok(Value::Object(map)) => Ok(Value::Object(map)),
        _ => Ok(Value::Object(Map::new())),
    }
}

fn nested_val<'a>(data: &'a Map<String, Value>, path: &[&str]) -> Option<&'a Value> {
    let mut current: Option<&Value> = None;
    for (idx, key) in path.iter().enumerate() {
        current = if idx == 0 {
            data.get(*key)
        } else {
            match current {
                Some(Value::Object(m)) if !is_tagged_non_dict(m) => m.get(*key),
                _ => return None,
            }
        };
    }
    current
}

fn has_non_empty(val: Option<&Value>) -> bool {
    let Some(v) = val else {
        return false;
    };
    match v {
        Value::String(s) => !s.trim().is_empty(),
        other => py_scalar_str(other).is_some_and(|s| !s.trim().is_empty()),
    }
}

const TOKEN_PATHS: &[&[&str]] = &[
    &["accessToken"],
    &["access_token"],
    &["tokens", "accessToken"],
    &["tokens", "access_token"],
    &["token", "accessToken"],
    &["token", "access_token"],
    &["credentials", "accessToken"],
    &["credentials", "access_token"],
    &["auth_session", "accessToken"],
    &["auth_session", "access_token"],
    &["auth_session", "session", "accessToken"],
    &["auth_session", "session", "access_token"],
];

const IDENTITY_PATHS: &[&[&str]] = &[
    &["email"],
    &["name"],
    &["label"],
    &["meta", "label"],
    &["tokens", "accountId"],
    &["tokens", "account_id"],
    &["tokens", "chatgptAccountId"],
    &["tokens", "chatgpt_account_id"],
    &["credentials", "accountId"],
    &["credentials", "account_id"],
    &["credentials", "chatgptAccountId"],
    &["credentials", "chatgpt_account_id"],
    &["credentials", "email"],
    &["providerSpecificData", "chatgptAccountId"],
    &["providerSpecificData", "chatgpt_account_id"],
    &["account_id"],
    &["chatgpt_account_id"],
    &["account", "id"],
    &["id"],
];

fn visit_sessions(item: &Value, path: &str, source_name: &Value, found: &mut Vec<Value>) {
    match item {
        Value::Object(map) if !is_tagged_non_dict(map) => {
            let has_token = TOKEN_PATHS
                .iter()
                .any(|p| has_non_empty(nested_val(map, p)));
            let has_identity = map.get("user").is_some_and(is_plain_dict)
                || IDENTITY_PATHS
                    .iter()
                    .any(|p| has_non_empty(nested_val(map, p)));
            if has_token && has_identity {
                let mut entry = Map::with_capacity(3);
                entry.insert("value".to_string(), item.clone());
                entry.insert("sourceName".to_string(), source_name.clone());
                entry.insert("path".to_string(), Value::String(path.to_string()));
                found.push(Value::Object(entry));
                return;
            }
            for (key, child) in map {
                if matches!(
                    key.as_str(),
                    "accessToken" | "access_token" | "sessionToken" | "session_token"
                ) {
                    continue;
                }
                let next_path = format!("{path}.{key}");
                visit_sessions(child, &next_path, source_name, found);
            }
        }
        Value::Array(arr) => {
            for (idx, child) in arr.iter().enumerate() {
                let next_path = format!("{path}[{idx}]");
                visit_sessions(child, &next_path, source_name, found);
            }
        }
        _ => {}
    }
}

pub fn collect_session_like_objects(
    value: serde_json::Value,
    source_name: Option<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let src = source_name.unwrap_or_else(|| Value::String("pasted-json".to_string()));
    let mut found = Vec::new();
    visit_sessions(&value, "$", &src, &mut found);
    Ok(Value::Array(found))
}

// ---------------------------------------------------------------------------
// B7: Full batch JSON-in -> JSON-out session converter
// ---------------------------------------------------------------------------

fn is_leap_year(y: i32) -> bool {
    (y % 4 == 0 && y % 100 != 0) || (y % 400 == 0)
}

fn days_in_month(y: i32, m: u32) -> u32 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(y) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

fn days_from_civil(y: i32, m: u32, d: u32) -> i64 {
    let y = i64::from(y) - if m <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = (y - era * 400) as u64;
    let m64 = u64::from(m);
    let d64 = u64::from(d);
    let doy = (153 * (if m64 > 2 { m64 - 3 } else { m64 + 9 }) + 2) / 5 + d64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe as i64 - 719_468
}

fn civil_from_days(z: i64) -> (i32, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = y + if m <= 2 { 1 } else { 0 };
    (y as i32, m as u32, d as u32)
}

fn format_utc_unix(secs: i64) -> String {
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (y, m, d) = civil_from_days(days);
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let ss = rem % 60;
    format!("{y:04}-{m:02}-{d:02}T{hh:02}:{mm:02}:{ss:02}Z")
}

fn parse_ascii_u32(bytes: &[u8]) -> Option<u32> {
    if bytes.is_empty() || !bytes.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let mut acc = 0u32;
    for &b in bytes {
        acc = acc.checked_mul(10)?.checked_add(u32::from(b - b'0'))?;
    }
    Some(acc)
}

/// Returns `(utc_seconds_assuming_tz_or_utc, was_aware)`.
fn parse_iso_seconds(raw: &str) -> Option<(i64, bool)> {
    if raw.is_empty() || !raw.is_ascii() {
        return None;
    }
    let replaced = raw.replace('Z', "+00:00");
    let b = replaced.as_bytes();
    if b.len() < 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let year = parse_ascii_u32(&b[0..4])? as i32;
    let month = parse_ascii_u32(&b[5..7])?;
    let day = parse_ascii_u32(&b[8..10])?;
    if !(1..=9999).contains(&year)
        || !(1..=12).contains(&month)
        || day < 1
        || day > days_in_month(year, month)
    {
        return None;
    }
    if b.len() == 10 {
        return Some((days_from_civil(year, month, day) * 86_400, false));
    }
    let rest = &b[11..];
    if rest.len() < 5 || rest[2] != b':' {
        return None;
    }
    let hour = parse_ascii_u32(&rest[0..2])?;
    let minute = parse_ascii_u32(&rest[3..5])?;
    if hour > 23 || minute > 59 {
        return None;
    }
    let mut pos = 5usize;
    let mut second = 0u32;
    if pos < rest.len() && rest[pos] == b':' {
        if pos + 3 > rest.len() {
            return None;
        }
        second = parse_ascii_u32(&rest[pos + 1..pos + 3])?;
        if second > 59 {
            return None;
        }
        pos += 3;
        if pos < rest.len() && (rest[pos] == b'.' || rest[pos] == b',') {
            pos += 1;
            let fstart = pos;
            while pos < rest.len() && rest[pos].is_ascii_digit() {
                pos += 1;
            }
            if pos == fstart {
                return None;
            }
        }
    }
    let (offset_secs, aware) = if pos == rest.len() {
        (0i64, false)
    } else {
        let tz = &rest[pos..];
        if tz == b"z" || tz == b"Z" {
            (0i64, true)
        } else {
            let sign: i64 = match tz[0] {
                b'+' => 1,
                b'-' => -1,
                _ => return None,
            };
            let t = &tz[1..];
            let (oh, om, os) = match t.len() {
                2 => (parse_ascii_u32(t)?, 0, 0),
                4 => (parse_ascii_u32(&t[0..2])?, parse_ascii_u32(&t[2..4])?, 0),
                5 if t[2] == b':' => (parse_ascii_u32(&t[0..2])?, parse_ascii_u32(&t[3..5])?, 0),
                6 => (
                    parse_ascii_u32(&t[0..2])?,
                    parse_ascii_u32(&t[2..4])?,
                    parse_ascii_u32(&t[4..6])?,
                ),
                8 if t[2] == b':' && t[5] == b':' => (
                    parse_ascii_u32(&t[0..2])?,
                    parse_ascii_u32(&t[3..5])?,
                    parse_ascii_u32(&t[6..8])?,
                ),
                _ => return None,
            };
            if oh > 23 || om > 59 || os > 59 {
                return None;
            }
            (
                sign * (i64::from(oh) * 3600 + i64::from(om) * 60 + i64::from(os)),
                true,
            )
        }
    };
    let secs = days_from_civil(year, month, day) * 86_400
        + i64::from(hour) * 3600
        + i64::from(minute) * 60
        + i64::from(second)
        - offset_secs;
    Some((secs, aware))
}

fn first_non_empty_val(candidates: &[Option<&Value>]) -> String {
    for cand in candidates.iter().flatten() {
        match cand {
            Value::String(s) => {
                let t = py_trim(s);
                if !t.is_empty() {
                    return t.to_string();
                }
            }
            Value::Null | Value::Array(_) | Value::Object(_) => continue,
            Value::Bool(b) => return if *b { "True" } else { "False" }.to_string(),
            Value::Number(n) => return n.to_string(),
        }
    }
    String::new()
}

fn first_non_empty_str(candidates: &[&str]) -> String {
    for &s in candidates {
        let t = py_trim(s);
        if !t.is_empty() {
            return t.to_string();
        }
    }
    String::new()
}

fn strip_unavailable(value: Value) -> Value {
    match value {
        Value::Object(map) => {
            let mut out = Map::with_capacity(map.len());
            for (k, v) in map {
                let drop = match &v {
                    Value::Null => true,
                    Value::String(s) => s.is_empty(),
                    Value::Array(a) => a.is_empty(),
                    _ => false,
                };
                if !drop {
                    out.insert(k, strip_unavailable(v));
                }
            }
            Value::Object(out)
        }
        Value::Array(arr) => Value::Array(
            arr.into_iter()
                .filter(|v| !v.is_null())
                .map(strip_unavailable)
                .collect(),
        ),
        other => other,
    }
}

fn base64url_json(value: &Value) -> String {
    let raw = serde_json::to_string(value).unwrap_or_default();
    URL_SAFE_NO_PAD.encode(raw.as_bytes())
}

/// Returns `Ok(None)` if a naive ISO string requires local-timezone Python conversion.
fn normalize_timestamp(val: Option<&Value>) -> Option<String> {
    let Some(v) = val else {
        return Some(String::new());
    };
    match v {
        Value::Null => Some(String::new()),
        Value::Bool(b) => Some(format_utc_unix(if *b { 1 } else { 0 })),
        Value::Number(n) => {
            let f = n.as_f64()?;
            if !f.is_finite() {
                return None;
            }
            let secs = if f > 1e11 { f / 1000.0 } else { f };
            Some(format_utc_unix(secs.floor() as i64))
        }
        Value::String(s) => {
            let t = py_trim(s);
            if t.is_empty() {
                return Some(String::new());
            }
            match parse_iso_seconds(t) {
                Some((secs, true)) => Some(format_utc_unix(secs)),
                Some((_, false)) => None, // naive ISO depends on local tz -> let Python fallback
                None => Some(t.to_string()),
            }
        }
        other => {
            let text = py_scalar_str(other).unwrap_or_default();
            let t = py_trim(&text);
            Some(t.to_string())
        }
    }
}

fn timestamp_from_unix_seconds(val: Option<&Value>) -> Option<String> {
    let Some(v) = val else {
        return Some(String::new());
    };
    let secs = match v {
        Value::Number(n) => n.as_f64(),
        Value::Bool(b) => Some(if *b { 1.0 } else { 0.0 }),
        Value::String(s) => py_trim(s).parse::<f64>().ok(),
        _ => None,
    };
    let Some(f) = secs else {
        return Some(String::new());
    };
    if !f.is_finite() || f == 0.0 {
        return Some(String::new());
    }
    let normalized = if f > 1e11 { f / 1000.0 } else { f };
    Some(format_utc_unix(normalized.floor() as i64))
}

fn to_unix_seconds_str(s: &str) -> i64 {
    let text = py_trim(s);
    if text.is_empty() {
        return 0;
    }
    if text.bytes().all(|b| b.is_ascii_digit()) {
        if let Ok(raw) = text.parse::<f64>() {
            return (if raw > 1e11 { raw / 1000.0 } else { raw }) as i64;
        }
        return 0;
    }
    parse_iso_seconds(text).map_or(0, |(secs, _)| secs)
}

fn build_synthetic_codex_id_token(
    email: &str,
    account_id: &str,
    plan_type: &str,
    user_id: &str,
    expires_at: &str,
    now_unix: i64,
) -> String {
    if account_id.is_empty() {
        return String::new();
    }
    let mut exp = now_unix + 90 * 24 * 60 * 60;
    if !expires_at.is_empty()
        && let Some((parsed_secs, true)) = parse_iso_seconds(expires_at)
    {
        exp = parsed_secs;
    }
    let mut auth = Map::new();
    auth.insert(
        "chatgpt_account_id".to_string(),
        Value::String(account_id.to_string()),
    );
    if !plan_type.is_empty() {
        auth.insert(
            "chatgpt_plan_type".to_string(),
            Value::String(plan_type.to_string()),
        );
    }
    if !user_id.is_empty() {
        auth.insert(
            "chatgpt_user_id".to_string(),
            Value::String(user_id.to_string()),
        );
    }
    let mut payload = Map::new();
    payload.insert("iat".to_string(), Value::Number(now_unix.into()));
    payload.insert("exp".to_string(), Value::Number(exp.into()));
    payload.insert(API_BASE_AUTH.to_string(), Value::Object(auth));
    if !email.is_empty() {
        payload.insert("email".to_string(), Value::String(email.to_string()));
        let mut prof = Map::new();
        prof.insert("email".to_string(), Value::String(email.to_string()));
        if !user_id.is_empty() {
            prof.insert("user_id".to_string(), Value::String(user_id.to_string()));
        }
        payload.insert(API_BASE_PROFILE.to_string(), Value::Object(prof));
    }
    let mut header = Map::new();
    header.insert("alg".to_string(), Value::String("none".to_string()));
    header.insert("typ".to_string(), Value::String("JWT".to_string()));
    header.insert("synthetic".to_string(), Value::Bool(true));
    format!(
        "{}.{}.",
        base64url_json(&Value::Object(header)),
        base64url_json(&Value::Object(payload))
    )
}

fn parse_priority(val: Option<&Value>) -> Result<i64, String> {
    let Some(v) = val else {
        return Ok(9);
    };
    if !is_py_truthy(v) {
        return Ok(9);
    }
    match v {
        Value::Bool(b) => Ok(if *b { 1 } else { 9 }),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Ok(i)
            } else if let Some(f) = n.as_f64() {
                Ok(f as i64)
            } else {
                Err("invalid priority".to_string())
            }
        }
        Value::String(s) => py_trim(s)
            .parse::<i64>()
            .map_err(|_| format!("invalid literal for int() with base 10: '{s}'")),
        _ => Err("int() argument must be a string or a number".to_string()),
    }
}

enum ConvertOneOutcome {
    Converted(Value),
    Skipped(String),
    NeedPythonFallback,
}

fn convert_one_session(
    record_val: &Value,
    exported_at: &str,
    now_unix: i64,
    source_name: &str,
    source_path: &str,
) -> ConvertOneOutcome {
    let Value::Object(record) = record_val else {
        return ConvertOneOutcome::Skipped("session is not a JSON object".to_string());
    };
    let access_token = first_non_empty_val(&[
        record.get("accessToken"),
        record.get("access_token"),
        nested_val(record, &["tokens", "accessToken"]),
        nested_val(record, &["tokens", "access_token"]),
        nested_val(record, &["token", "accessToken"]),
        nested_val(record, &["token", "access_token"]),
        nested_val(record, &["credentials", "accessToken"]),
        nested_val(record, &["credentials", "access_token"]),
        nested_val(record, &["auth_session", "accessToken"]),
        nested_val(record, &["auth_session", "access_token"]),
        nested_val(record, &["auth_session", "session", "accessToken"]),
        nested_val(record, &["auth_session", "session", "access_token"]),
    ]);
    if access_token.is_empty() {
        return ConvertOneOutcome::Skipped("missing accessToken".to_string());
    }
    let session_token = first_non_empty_val(&[
        record.get("sessionToken"),
        record.get("session_token"),
        nested_val(record, &["tokens", "sessionToken"]),
        nested_val(record, &["tokens", "session_token"]),
    ]);
    let refresh_token = first_non_empty_val(&[
        record.get("refreshToken"),
        record.get("refresh_token"),
        nested_val(record, &["tokens", "refreshToken"]),
        nested_val(record, &["tokens", "refresh_token"]),
        nested_val(record, &["token", "refreshToken"]),
        nested_val(record, &["token", "refresh_token"]),
        nested_val(record, &["credentials", "refresh_token"]),
    ]);
    let input_id_token = first_non_empty_val(&[
        record.get("idToken"),
        record.get("id_token"),
        nested_val(record, &["tokens", "idToken"]),
        nested_val(record, &["tokens", "id_token"]),
        nested_val(record, &["token", "idToken"]),
        nested_val(record, &["token", "id_token"]),
        nested_val(record, &["credentials", "id_token"]),
    ]);

    let payload_val = parse_jwt_payload(Value::String(access_token.clone()))
        .unwrap_or_else(|_| Value::Object(Map::new()));
    let id_payload_val = parse_jwt_payload(Value::String(input_id_token.clone()))
        .unwrap_or_else(|_| Value::Object(Map::new()));
    let empty_map = Map::new();
    let payload = payload_val.as_object().unwrap_or(&empty_map);
    let id_payload = id_payload_val.as_object().unwrap_or(&empty_map);
    let auth = payload
        .get(API_BASE_AUTH)
        .and_then(|v| v.as_object())
        .unwrap_or(&empty_map);
    let id_auth = id_payload
        .get(API_BASE_AUTH)
        .and_then(|v| v.as_object())
        .unwrap_or(&empty_map);
    let profile = payload
        .get(API_BASE_PROFILE)
        .and_then(|v| v.as_object())
        .unwrap_or(&empty_map);

    let expires_at = if !refresh_token.is_empty() {
        String::new()
    } else {
        let Some(t0) = timestamp_from_unix_seconds(payload.get("exp")) else {
            return ConvertOneOutcome::NeedPythonFallback;
        };
        let Some(t1) = normalize_timestamp(record.get("expires")) else {
            return ConvertOneOutcome::NeedPythonFallback;
        };
        let Some(t2) = normalize_timestamp(record.get("expiresAt")) else {
            return ConvertOneOutcome::NeedPythonFallback;
        };
        let Some(t3) = normalize_timestamp(record.get("expired")) else {
            return ConvertOneOutcome::NeedPythonFallback;
        };
        let Some(t4) = normalize_timestamp(record.get("expires_at")) else {
            return ConvertOneOutcome::NeedPythonFallback;
        };
        first_non_empty_str(&[&t0, &t1, &t2, &t3, &t4])
    };
    let access_token_expires_at = if !refresh_token.is_empty() {
        String::new()
    } else {
        match timestamp_from_unix_seconds(payload.get("exp")) {
            Some(s) => s,
            None => return ConvertOneOutcome::NeedPythonFallback,
        }
    };

    let email = first_non_empty_val(&[
        nested_val(record, &["user", "email"]),
        record.get("email"),
        nested_val(record, &["meta", "label"]),
        record.get("label"),
        nested_val(record, &["credentials", "email"]),
        nested_val(record, &["providerSpecificData", "email"]),
        profile.get("email"),
        id_payload.get("email"),
        payload.get("email"),
    ]);
    let codex_id = if record.get("provider") == Some(&Value::String("codex".to_string())) {
        record.get("id")
    } else {
        None
    };
    let account_id = first_non_empty_val(&[
        nested_val(record, &["account", "id"]),
        record.get("account_id"),
        record.get("accountId"),
        record.get("chatgptAccountId"),
        record.get("chatgpt_account_id"),
        nested_val(record, &["meta", "chatgptAccountId"]),
        nested_val(record, &["meta", "chatgpt_account_id"]),
        nested_val(record, &["tokens", "accountId"]),
        nested_val(record, &["tokens", "account_id"]),
        nested_val(record, &["tokens", "chatgptAccountId"]),
        nested_val(record, &["tokens", "chatgpt_account_id"]),
        nested_val(record, &["providerSpecificData", "chatgptAccountId"]),
        nested_val(record, &["providerSpecificData", "chatgpt_account_id"]),
        nested_val(record, &["credentials", "chatgpt_account_id"]),
        auth.get("chatgpt_account_id"),
        id_auth.get("chatgpt_account_id"),
        codex_id,
    ]);
    let chatgpt_account_id = {
        let base = first_non_empty_val(&[
            record.get("chatgptAccountId"),
            record.get("chatgpt_account_id"),
        ]);
        if base.is_empty() {
            account_id.clone()
        } else {
            base
        }
    };
    let workspace_id = first_non_empty_val(&[
        nested_val(record, &["account", "workspaceId"]),
        nested_val(record, &["account", "workspace_id"]),
        record.get("workspaceId"),
        record.get("workspace_id"),
        nested_val(record, &["meta", "workspaceId"]),
        nested_val(record, &["meta", "workspace_id"]),
        nested_val(record, &["providerSpecificData", "workspaceId"]),
        nested_val(record, &["providerSpecificData", "workspace_id"]),
        payload.get("workspace_id"),
        id_payload.get("workspace_id"),
    ]);
    let user_id = first_non_empty_val(&[
        nested_val(record, &["user", "id"]),
        record.get("user_id"),
        record.get("userId"),
        record.get("chatgptUserId"),
        record.get("chatgpt_user_id"),
        nested_val(record, &["providerSpecificData", "chatgptUserId"]),
        nested_val(record, &["providerSpecificData", "chatgpt_user_id"]),
        auth.get("chatgpt_user_id"),
        auth.get("user_id"),
        id_auth.get("chatgpt_user_id"),
        id_auth.get("user_id"),
        profile.get("user_id"),
        payload.get("sub"),
    ]);
    let plan_type = first_non_empty_val(&[
        nested_val(record, &["account", "planType"]),
        nested_val(record, &["account", "plan_type"]),
        record.get("planType"),
        record.get("plan_type"),
        nested_val(record, &["providerSpecificData", "chatgptPlanType"]),
        nested_val(record, &["providerSpecificData", "chatgpt_plan_type"]),
        nested_val(record, &["credentials", "plan_type"]),
        auth.get("chatgpt_plan_type"),
        id_auth.get("chatgpt_plan_type"),
    ]);

    let name = first_non_empty_str(&[&email, source_name, "ChatGPT Account"]);
    let synthetic_id_token = if !input_id_token.is_empty() {
        String::new()
    } else {
        build_synthetic_codex_id_token(
            &email,
            &account_id,
            &plan_type,
            &user_id,
            &expires_at,
            now_unix,
        )
    };
    let id_token = first_non_empty_str(&[&input_id_token, &synthetic_id_token]);
    let disabled = record.get("disabled").is_some_and(is_py_truthy);

    let priority = match parse_priority(record.get("priority")) {
        Ok(p) => p,
        Err(msg) => return ConvertOneOutcome::Skipped(msg),
    };
    let Some(created_norm) = normalize_timestamp(record.get("createdAt")) else {
        return ConvertOneOutcome::NeedPythonFallback;
    };
    let Some(updated_norm) = normalize_timestamp(record.get("updatedAt")) else {
        return ConvertOneOutcome::NeedPythonFallback;
    };
    let created_at = if created_norm.is_empty() {
        exported_at.to_string()
    } else {
        created_norm
    };
    let updated_at = if updated_norm.is_empty() {
        exported_at.to_string()
    } else {
        updated_norm
    };

    let cpa = strip_unavailable(serde_json::json!({
        "type": "codex",
        "account_id": account_id,
        "chatgpt_account_id": account_id,
        "email": email,
        "name": name,
        "plan_type": plan_type,
        "chatgpt_plan_type": plan_type,
        "id_token": id_token,
        "id_token_synthetic": if !synthetic_id_token.is_empty() { Value::Bool(true) } else { Value::Null },
        "access_token": access_token,
        "refresh_token": refresh_token,
        "session_token": session_token,
        "last_refresh": exported_at,
        "expired": expires_at,
        "disabled": if disabled { Value::Bool(true) } else { Value::Null },
    }));

    let account_note = first_non_empty_val(&[
        record.get("account_note"),
        record.get("accountInfo"),
        record.get("account_info"),
        record.get("note"),
        record.get("notes"),
        record.get("remark"),
    ]);
    let cockpit = serde_json::json!({
        "type": "codex",
        "id_token": id_token,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "account_id": account_id,
        "last_refresh": exported_at,
        "email": email,
        "expired": expires_at,
        "account_note": account_note,
    });

    let at_exp_unix = to_unix_seconds_str(&access_token_expires_at);
    let sub2api_account = strip_unavailable(serde_json::json!({
        "name": name,
        "platform": "openai",
        "type": "oauth",
        "expires_at": if at_exp_unix != 0 { Value::Number(at_exp_unix.into()) } else { Value::Null },
        "auto_pause_on_expired": if !access_token_expires_at.is_empty() { Value::Bool(true) } else { Value::Null },
        "concurrency": 10,
        "priority": 1,
        "credentials": {
            "access_token": access_token,
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": user_id,
            "email": email,
            "expires_at": expires_at,
            "plan_type": plan_type,
        },
        "extra": {
            "email": email,
            "email_key": py_trim(&email).to_lowercase(),
            "name": name,
            "source": "chatgpt_web_session",
            "last_refresh": exported_at,
        },
    }));

    let test_status = {
        let base = first_non_empty_val(&[record.get("testStatus"), record.get("test_status")]);
        if base.is_empty() {
            "active".to_string()
        } else {
            base
        }
    };
    let nine_router = strip_unavailable(serde_json::json!({
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "expiresAt": expires_at,
        "testStatus": test_status,
        "providerSpecificData": {
            "chatgptAccountId": account_id,
            "chatgptPlanType": plan_type,
        },
        "id": account_id,
        "provider": "codex",
        "authType": "oauth",
        "name": name,
        "email": email,
        "priority": priority,
        "isActive": !disabled,
        "createdAt": created_at,
        "updatedAt": updated_at,
    }));

    let codex_auth_json = serde_json::json!({
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": Value::Null,
        "tokens": {
            "id_token": id_token,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "account_id": account_id,
        },
        "last_refresh": exported_at,
    });

    let axonhub_refresh = if refresh_token.is_empty() {
        AXONHUB_PLACEHOLDER_REFRESH_TOKEN
    } else {
        refresh_token.as_str()
    };
    let axonhub_last = if expires_at.is_empty() {
        exported_at
    } else {
        expires_at.as_str()
    };
    let axonhub = strip_unavailable(serde_json::json!({
        "auth_mode": "chatgpt",
        "last_refresh": axonhub_last,
        "tokens": {
            "access_token": access_token,
            "refresh_token": axonhub_refresh,
            "id_token": id_token,
        },
        "axonhub_refresh_token_placeholder": if refresh_token.is_empty() { Value::Bool(true) } else { Value::Null },
        "axonhub_note": if refresh_token.is_empty() {
            Value::String("refresh_token is a placeholder; access_token works only until it expires.".to_string())
        } else {
            Value::Null
        },
    }));

    let codex_manager = serde_json::json!({
        "tokens": strip_unavailable(serde_json::json!({
            "access_token": access_token,
            "refresh_token": refresh_token,
            "id_token": input_id_token,
            "account_id": account_id,
            "chatgpt_account_id": chatgpt_account_id,
        })),
        "meta": strip_unavailable(serde_json::json!({
            "label": name,
            "workspace_id": workspace_id,
            "chatgpt_account_id": chatgpt_account_id,
            "note": "Imported from ChatGPT session",
        })),
    });

    ConvertOneOutcome::Converted(serde_json::json!({
        "sourceName": source_name,
        "sourcePath": source_path,
        "email": email,
        "name": name,
        "expiresAt": expires_at,
        "accessTokenExpiresAt": access_token_expires_at,
        "cpa": cpa,
        "cockpit": cockpit,
        "nineRouter": nine_router,
        "codexAuthJson": codex_auth_json,
        "axonHub": axonhub,
        "codexManager": codex_manager,
        "sub2apiAccount": sub2api_account,
    }))
}

/// Convert raw JSON text containing one or many session objects directly in Rust.
/// Returns `Ok(None)` only when a naive timestamp needs local-timezone Python fallback.
pub fn convert_sessions_json(
    raw_json: &str,
    fmt: &str,
    now_iso: &str,
    source_name: &str,
    now_unix: i64,
) -> Result<Option<String>, String> {
    let trimmed = raw_json.strip_prefix('\u{feff}').unwrap_or(raw_json);
    let parsed: Value =
        serde_json::from_str(trimmed).map_err(|e| format!("ValueError: invalid JSON: {e}"))?;
    let src_val = Value::String(source_name.to_string());
    let mut sources = Vec::new();
    visit_sessions(&parsed, "$", &src_val, &mut sources);

    let exported_at = if now_iso.is_empty() {
        format_utc_unix(now_unix)
    } else {
        match normalize_timestamp(Some(&Value::String(now_iso.to_string()))) {
            Some(s) => s,
            None => return Ok(None),
        }
    };
    let mut converted: Vec<Value> = Vec::with_capacity(sources.len());
    let mut skipped: Vec<Value> = Vec::new();
    for (index, item) in sources.iter().enumerate() {
        let obj = item.as_object();
        let val = obj.and_then(|m| m.get("value")).unwrap_or(&Value::Null);
        let sname = obj
            .and_then(|m| m.get("sourceName"))
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or("pasted-json");
        let default_path = format!("$[{index}]");
        let spath = obj
            .and_then(|m| m.get("path"))
            .and_then(|v| v.as_str())
            .filter(|s| !s.is_empty())
            .unwrap_or(&default_path);
        match convert_one_session(val, &exported_at, now_unix, sname, spath) {
            ConvertOneOutcome::Converted(v) => converted.push(v),
            ConvertOneOutcome::Skipped(reason) => {
                skipped.push(serde_json::json!({
                    "sourceName": sname,
                    "path": obj.and_then(|m| m.get("path")).and_then(|v| v.as_str()).unwrap_or(""),
                    "reason": reason,
                }));
            }
            ConvertOneOutcome::NeedPythonFallback => return Ok(None),
        }
    }

    let fmt_lc = if fmt.is_empty() {
        "sub2api".to_string()
    } else {
        fmt.to_lowercase()
    };
    let output = if converted.is_empty() {
        Value::Null
    } else if fmt_lc == "sub2api" {
        let accounts: Vec<Value> = converted
            .iter()
            .map(|c| c.get("sub2apiAccount").cloned().unwrap_or(Value::Null))
            .collect();
        serde_json::json!({
            "exported_at": exported_at,
            "proxies": [],
            "accounts": accounts,
        })
    } else {
        let key = match fmt_lc.as_str() {
            "cpa" => "cpa",
            "cockpit" => "cockpit",
            "9router" => "nineRouter",
            "codex" => "codexAuthJson",
            "axonhub" => "axonHub",
            "codexmanager" => "codexManager",
            _ => "cpa",
        };
        let docs: Vec<Value> = converted
            .iter()
            .map(|c| c.get(key).cloned().unwrap_or(Value::Null))
            .collect();
        if docs.len() == 1 {
            docs.into_iter().next().unwrap_or(Value::Null)
        } else {
            Value::Array(docs)
        }
    };

    let output_text = if output.is_null() {
        String::new()
    } else {
        serde_json::to_string_pretty(&output).map_err(|e| format!("ValueError: {e}"))?
    };

    let envelope = serde_json::json!({
        "sessions": sources,
        "converted": converted,
        "skipped": skipped,
        "output": output,
        "outputText": output_text,
    });
    let encoded = serde_json::to_string(&envelope).map_err(|e| format!("ValueError: {e}"))?;
    Ok(Some(encoded))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn jwt_strip_and_collect_cases() {
        let tok =
            "eyJhbGciOiJub25lIn0.eyJlbWFpbCI6InVzZXJAZXhhbXBsZS5jb20iLCJleHAiOjE3MDAwMDAwMDB9.";
        let parsed = parse_jwt_payload(json!(tok)).unwrap();
        assert_eq!(parsed["email"], "user@example.com");
        assert_eq!(parse_jwt_payload(json!("not-a-jwt")).unwrap(), json!({}));

        let collected = collect_session_like_objects(
            json!({"accounts": [{"email": "a@b.com", "access_token": "tok1"}]}),
            None,
        )
        .unwrap();
        assert_eq!(collected.as_array().unwrap().len(), 1);
        assert_eq!(collected[0]["path"], "$.accounts[0]");

        let batch = convert_sessions_json(
            r#"{"accounts":[{"email":"a@b.com","access_token":"eyJhbGciOiJub25lIn0.eyJlbWFpbCI6ImFAYi5jb20iLCJleHAiOjE4OTM0NTYwMDB9.","account_id":"acc_1"}]}"#,
            "sub2api",
            "2026-04-01T12:00:00Z",
            "test.json",
            1_775_044_800,
        )
        .expect("ok")
        .expect("some");
        let parsed_out: Value = serde_json::from_str(&batch).expect("json");
        assert_eq!(parsed_out["converted"].as_array().unwrap().len(), 1);
        assert_eq!(
            parsed_out["output"]["accounts"][0]["credentials"]["chatgpt_account_id"],
            "acc_1"
        );
    }
}
