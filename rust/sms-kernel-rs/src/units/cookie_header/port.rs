//! Rust port of the cookie-header helpers in `sms_tool/kernel/cookie_header.py`.

#![forbid(unsafe_code)]

use std::collections::BTreeMap;

use serde_json::Value;
use sms_py_common::pytext::{py_str_bridge_val, py_trim};

const SESSION_COOKIE_PREFIXES: [&str; 2] = [
    "__Secure-next-auth.session-token",
    "next-auth.session-token",
];

/// Python `"" if value is None else str(value).strip()`.
fn text_of(value: &Value) -> String {
    match value {
        Value::Null => String::new(),
        other => py_trim(&py_str_bridge_val(other)).to_string(),
    }
}

fn cookie_pairs_value(value: &Value, out: &mut Vec<(String, String)>) {
    match value {
        Value::Null => {}
        Value::Object(map) => {
            for (key, item) in map {
                let name = py_trim(key);
                if !name.is_empty() {
                    out.push((name.to_string(), text_of(item)));
                }
            }
        }
        Value::Array(items) => {
            for item in items {
                if let Value::Object(map) = item {
                    let name = text_of(map.get("name").unwrap_or(&Value::Null));
                    if !name.is_empty() {
                        out.push((name, text_of(map.get("value").unwrap_or(&Value::Null))));
                    }
                } else {
                    cookie_pairs_value(item, out);
                }
            }
        }
        other => {
            let text = text_of(other);
            for part in text.split(';') {
                let (name, cookie_value) = match part.split_once('=') {
                    Some((name, value)) => (name, value),
                    None => (part, ""),
                };
                let name = py_trim(name);
                if !name.is_empty() {
                    out.push((
                        name.to_string(),
                        py_trim(cookie_value).trim_matches('"').to_string(),
                    ));
                }
            }
        }
    }
}

fn cookie_header_text_value(value: &Value) -> String {
    let mut pairs = Vec::new();
    cookie_pairs_value(value, &mut pairs);
    pairs
        .iter()
        .filter(|(name, _)| !name.is_empty())
        .map(|(name, item)| format!("{name}={item}"))
        .collect::<Vec<_>>()
        .join("; ")
}

/// Normalise an ASCII decimal digit string for numeric ordering (`"007"` -> `"7"`).
fn normalized_digits(index: &str) -> (usize, String) {
    let trimmed = index.trim_start_matches('0');
    let digits = if trimmed.is_empty() { "0" } else { trimmed };
    (digits.len(), digits.to_string())
}

/// `session_token_from_cookie`.
pub fn session_token_from_cookie(value: serde_json::Value) -> Result<String, String> {
    let raw = match &value {
        Value::String(s) => s.clone(),
        other => cookie_header_text_value(other),
    };
    let mut chunks: BTreeMap<(usize, String), String> = BTreeMap::new();
    for item in raw.split(';') {
        let Some((name_part, cookie_value)) = item.split_once('=') else {
            continue;
        };
        if cookie_value.is_empty() {
            continue;
        }
        let name = py_trim(name_part);
        for prefix in SESSION_COOKIE_PREFIXES {
            if name == prefix {
                return Ok(cookie_value.to_string());
            }
            let Some(rest) = name.strip_prefix(prefix) else {
                continue;
            };
            let Some(index) = rest.strip_prefix('.') else {
                continue;
            };
            if index.is_empty() {
                continue;
            }
            // Python `index.isdigit()` accepts any Unicode decimal digit and
            // `int(index)` reads its numeric value; non-ASCII digits are kept
            // as a parse error rather than being silently dropped.
            if index.chars().all(|c| c.is_ascii_digit()) {
                chunks.insert(normalized_digits(index), cookie_value.to_string());
            } else if index.chars().all(|c| c.is_numeric()) {
                return Err(format!(
                    "ValueError: invalid literal for int() with base 10: '{index}'"
                ));
            }
        }
    }
    Ok(chunks.into_values().collect::<Vec<_>>().join(""))
}
