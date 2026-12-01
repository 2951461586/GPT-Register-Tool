//! Rust batch session-JSON redaction and session-file state reader for `sms_tool/desktop/read.py`.
//!
//! Eliminates the per-row Python `_enc` -> `json.dumps` -> Rust -> `json.loads` -> `_dec`
//! round-trip during desktop account snapshots by parsing raw SQLite session JSON and
//! disk session files directly in Rust across worker threads with the GIL released.

#![forbid(unsafe_code)]

use std::borrow::Cow;
use std::collections::HashSet;
use std::fs;
use std::sync::OnceLock;
use std::thread;

use regex::bytes::{Regex as BytesRegex, RegexBuilder as BytesRegexBuilder};
use regex::{Regex, RegexBuilder};
use serde::Deserialize;
use serde_json::{Map, Value};

use crate::units::store_normalize::port::{
    _jwt_account_type, _looks_codex_refresh_token, normalize_account_type_str, py_str_or_empty,
    trim_py_whitespace,
};

const POLICY_JSON: &str = include_str!("../../../../../sensitive_policy.json");

#[derive(Deserialize)]
struct RawPattern {
    #[serde(default)]
    pattern: String,
    #[serde(default)]
    replacement: String,
}

#[derive(Deserialize)]
struct RawPolicy {
    #[serde(default)]
    redacted_value: String,
    #[serde(default)]
    text_patterns: Vec<RawPattern>,
    #[serde(default)]
    sensitive_keys: Vec<String>,
    #[serde(default)]
    safe_key_suffixes: Vec<String>,
    #[serde(default)]
    sensitive_key_fragments: Vec<String>,
    #[serde(default)]
    safe_key_paths: Vec<String>,
}

struct TextRule {
    re_unicode: Regex,
    re_ascii: BytesRegex,
    rep: String,
    /// Optional byte that MUST appear in any matching string (sound pre-filter).
    required_byte: Option<u8>,
}

struct CompiledPolicy {
    redacted: String,
    rules: Vec<TextRule>,
    keys: HashSet<String>,
    safe_suffixes: Vec<String>,
    fragments: Vec<String>,
    safe_paths: Vec<String>,
}

/// Parsed non-secret state extracted from a single session JSON file.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SessionFileState {
    pub has_access_token: bool,
    pub has_refresh_token: bool,
    pub account_type: String,
    pub at_probe_status_code: String,
}

fn compiled_policy() -> Result<&'static CompiledPolicy, String> {
    static CACHE: OnceLock<Result<CompiledPolicy, String>> = OnceLock::new();
    CACHE
        .get_or_init(build_policy)
        .as_ref()
        .map_err(Clone::clone)
}

/// Rewrite Python `\s` (includes `\x1c-\x1f`) into an equivalent Rust regex.
fn py_regex(pat: &str, ascii: bool) -> String {
    let ws_in_cls = if ascii {
        r"\t\n\x0b\x0c\r \x1c-\x1f"
    } else {
        r"\s\x1c-\x1f"
    };
    let ws_out_cls = if ascii {
        r"[\t\n\x0b\x0c\r \x1c-\x1f]"
    } else {
        r"[\s\x1c-\x1f]"
    };
    let (mut out, mut cls, mut esc) = (String::with_capacity(pat.len() + 24), false, false);
    if ascii {
        out.push_str("(?-u)");
    }
    for ch in pat.chars() {
        if esc {
            esc = false;
            if ch == 's' {
                out.push_str(if cls { ws_in_cls } else { ws_out_cls });
            } else {
                out.push('\\');
                out.push(ch);
            }
        } else if ch == '\\' {
            esc = true;
        } else {
            if ch == '[' {
                cls = true;
            } else if ch == ']' {
                cls = false;
            }
            out.push(ch);
        }
    }
    if esc {
        out.push('\\');
    }
    out
}

/// Find a single mandatory top-level literal ASCII delimiter (`@`, `://`, `:`, `_`, `-`)
/// outside character classes, groups, and optional quantifiers.
///
/// Soundness: only returns a byte that appears unescaped at parenthesis depth 0,
/// outside `[...]`, not immediately followed by `?`/`*`/`{0`, and only when the
/// pattern contains no top-level `|` alternation.
fn mandatory_top_level_byte(pat: &str) -> Option<u8> {
    let bytes = pat.as_bytes();
    let (mut i, mut depth, mut in_cls, mut esc) = (0usize, 0usize, false, false);
    let mut best: Option<(u8, u8)> = None; // (priority, byte)
    while i < bytes.len() {
        let b = bytes[i];
        if esc {
            esc = false;
            i += 1;
            continue;
        }
        if b == b'\\' {
            esc = true;
            i += 1;
            continue;
        }
        if in_cls {
            if b == b']' {
                in_cls = false;
            }
            i += 1;
            continue;
        }
        match b {
            b'[' => in_cls = true,
            b'(' => depth += 1,
            b')' => depth = depth.saturating_sub(1),
            b'|' if depth == 0 => return None,
            _ if depth == 0 && matches!(b, b'@' | b'/' | b'-' | b'_' | b':') => {
                let next = bytes.get(i + 1).copied();
                if !matches!(next, Some(b'?' | b'*' | b'{')) {
                    let prio = match b {
                        b'@' => 5,
                        b'/' => 4,
                        b':' => 3,
                        b'_' => 2,
                        b'-' => 1,
                        _ => 0,
                    };
                    if best.is_none_or(|(p, _)| prio > p) {
                        best = Some((prio, b));
                    }
                }
            }
            _ => {}
        }
        i += 1;
    }
    best.map(|(_, b)| b)
}

fn compile_re(pat: &str) -> Result<Regex, String> {
    RegexBuilder::new(pat)
        .size_limit(16 * 1024 * 1024)
        .dfa_size_limit(16 * 1024 * 1024)
        .build()
        .map_err(|e| format!("ValueError: {e}"))
}

fn compile_ascii_re(pat: &str) -> Result<BytesRegex, String> {
    BytesRegexBuilder::new(pat)
        .unicode(false)
        .size_limit(16 * 1024 * 1024)
        .dfa_size_limit(16 * 1024 * 1024)
        .build()
        .map_err(|e| format!("ValueError: {e}"))
}

fn build_policy() -> Result<CompiledPolicy, String> {
    let raw: RawPolicy =
        serde_json::from_str(POLICY_JSON).map_err(|e| format!("ValueError: {e}"))?;
    let redacted = if raw.redacted_value.is_empty() {
        "[REDACTED]".into()
    } else {
        raw.redacted_value
    };
    let dollar = Regex::new(r"\$(\d+)").map_err(|e| format!("ValueError: {e}"))?;
    let norm = |rep: &str| {
        let s = if rep.is_empty() {
            redacted.as_str()
        } else {
            rep
        };
        dollar.replace_all(s, "$${$1}").into_owned()
    };
    let mut rules = Vec::with_capacity(raw.text_patterns.len());
    for item in &raw.text_patterns {
        let re_unicode = compile_re(&py_regex(&item.pattern, false))?;
        let re_ascii = compile_ascii_re(&py_regex(&item.pattern, true))?;
        let required_byte = mandatory_top_level_byte(&item.pattern);
        rules.push(TextRule {
            re_unicode,
            re_ascii,
            rep: norm(&item.replacement),
            required_byte,
        });
    }
    Ok(CompiledPolicy {
        redacted,
        rules,
        keys: raw
            .sensitive_keys
            .into_iter()
            .map(|s| s.to_lowercase())
            .collect(),
        safe_suffixes: raw.safe_key_suffixes,
        fragments: raw.sensitive_key_fragments,
        safe_paths: raw
            .safe_key_paths
            .into_iter()
            .map(|s| s.to_lowercase())
            .collect(),
    })
}

fn sanitize_str(text: String, policy: &CompiledPolicy) -> String {
    if text.len() < 4 {
        return text;
    }
    let is_ascii = text.is_ascii();
    let mut cur: Cow<'_, str> = Cow::Borrowed(&text);
    for rule in &policy.rules {
        if let Some(byte) = rule.required_byte
            && !cur.as_bytes().contains(&byte)
        {
            continue;
        }
        if is_ascii {
            if let Cow::Owned(bytes) = rule.re_ascii.replace_all(cur.as_bytes(), rule.rep.as_bytes())
                && let Ok(s) = String::from_utf8(bytes)
            {
                cur = Cow::Owned(s);
            }
        } else if let Cow::Owned(r) = rule.re_unicode.replace_all(&cur, rule.rep.as_str()) {
            cur = Cow::Owned(r);
        }
    }
    match cur {
        Cow::Borrowed(_) => text,
        Cow::Owned(s) => s,
    }
}

fn is_sensitive(lowered: &str, cur_path: &str, p: &CompiledPolicy) -> bool {
    let exempt = !cur_path.is_empty()
        && p.safe_paths.iter().any(|e| {
            cur_path == e
                || (cur_path.len() > e.len()
                    && cur_path.ends_with(e.as_str())
                    && cur_path.as_bytes()[cur_path.len() - e.len() - 1] == b'.')
        });
    if exempt {
        return false;
    }
    p.keys.contains(lowered)
        || (!p
            .safe_suffixes
            .iter()
            .any(|s| lowered.ends_with(s.as_str()))
            && p.fragments.iter().any(|f| lowered.contains(f.as_str())))
}

fn sanitize_value(value: Value, key: &str, path: &str, policy: &CompiledPolicy) -> Value {
    let lowered = key.to_lowercase();
    let cur_path: Cow<'_, str> = match (path.is_empty(), lowered.is_empty()) {
        (true, _) => Cow::Borrowed(&lowered),
        (false, true) => Cow::Owned(format!("{path}.")),
        (false, false) => Cow::Owned(format!("{path}.{lowered}")),
    };
    if is_sensitive(&lowered, &cur_path, policy) {
        return match value {
            Value::Null => Value::Null,
            Value::String(ref s) if s.is_empty() => value,
            _ => Value::String(policy.redacted.clone()),
        };
    }
    match value {
        Value::String(s) => Value::String(sanitize_str(s, policy)),
        Value::Array(items) => Value::Array(
            items
                .into_iter()
                .map(|x| sanitize_value(x, "", path, policy))
                .collect(),
        ),
        Value::Object(map) => {
            let mut out = Map::with_capacity(map.len());
            for (k, v) in map {
                let sv = sanitize_value(v, &k, &cur_path, policy);
                out.insert(k, sv);
            }
            Value::Object(out)
        }
        other => other,
    }
}

fn sanitize_one_raw_json(raw: &str, policy: &CompiledPolicy) -> Value {
    let parsed = serde_json::from_str::<Value>(raw).unwrap_or_else(|_| Value::Object(Map::new()));
    sanitize_value(parsed, "", "", policy)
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
}
