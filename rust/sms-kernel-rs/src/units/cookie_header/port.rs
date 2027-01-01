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

/// Unicode `Nd` (decimal digit) blocks: each entry is the code point of `0`.
const UNICODE_DECIMAL_ZEROS: [u32; 68] = [
    0x0030, 0x0660, 0x06F0, 0x07C0, 0x0966, 0x09E6, 0x0A66, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6,
    0x0D66, 0x0DE6, 0x0E50, 0x0ED0, 0x0F20, 0x1040, 0x1090, 0x17E0, 0x1810, 0x1946, 0x19D0, 0x1A80,
    0x1A90, 0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620, 0xA8D0, 0xA900, 0xA9D0, 0xA9F0, 0xAA50, 0xABF0,
    0xFF10, 0x104A0, 0x10D30, 0x11066, 0x110F0, 0x11136, 0x111D0, 0x112F0, 0x11450, 0x114D0, 0x11650,
    0x116C0, 0x11730, 0x118E0, 0x11950, 0x11C50, 0x11D50, 0x11DA0, 0x11F50, 0x16A60, 0x16AC0, 0x16B50,
    0x1D7CE, 0x1D7D8, 0x1D7E2, 0x1D7EC, 0x1D7F6, 0x1E140, 0x1E2F0, 0x1E4F0, 0x1E950, 0x1FBF0,
];

/// Characters where Python `str.isdigit()` is true but `int()` rejects them
/// (superscripts, subscripts, circled digits and friends).
const PY_ISDIGIT_ONLY_RANGES: [(u32, u32); 20] = [
    (0x00B2, 0x00B3), (0x00B9, 0x00B9), (0x1369, 0x1371), (0x19DA, 0x19DA), (0x2070, 0x2070),
    (0x2074, 0x2079), (0x2080, 0x2089), (0x2460, 0x2468), (0x2474, 0x247C), (0x2488, 0x2490),
    (0x24EA, 0x24EA), (0x24F5, 0x24FD), (0x24FF, 0x24FF), (0x2776, 0x277E), (0x2780, 0x2788),
    (0x278A, 0x2792), (0x10A40, 0x10A43), (0x10E60, 0x10E68), (0x11052, 0x1105A), (0x1F100, 0x1F10A),
];

fn unicode_decimal(c: char) -> Option<u8> {
    let cp = c as u32;
    for zero in UNICODE_DECIMAL_ZEROS {
        if cp >= zero && cp < zero + 10 {
            return Some((cp - zero) as u8);
        }
    }
    None
}

fn is_python_isdigit(c: char) -> bool {
    if unicode_decimal(c).is_some() {
        return true;
    }
    let cp = c as u32;
    PY_ISDIGIT_ONLY_RANGES.iter().any(|(lo, hi)| cp >= *lo && cp <= *hi)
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
            // Python: `index.isdigit()` gates the parse, then `int(index)` reads
            // any Unicode decimal digit (Nd). A digit that is not decimal (for
            // example the superscript '²') reaches `int()` and raises.
            if index.chars().all(|c| unicode_decimal(c).is_some()) {
                let ascii: String = index
                    .chars()
                    .filter_map(|c| unicode_decimal(c).map(|d| char::from(b'0' + d)))
                    .collect();
                chunks.insert(normalized_digits(&ascii), cookie_value.to_string());
            } else if index.chars().all(is_python_isdigit) {
                return Err(format!(
                    "ValueError: invalid literal for int() with base 10: '{index}'"
                ));
            }
        }
    }
    Ok(chunks.into_values().collect::<Vec<_>>().join(""))
}
