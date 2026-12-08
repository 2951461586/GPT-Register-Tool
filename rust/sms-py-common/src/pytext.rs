//! Shared Python-compatible whitespace, repr/stringification, and percent-encoding helpers.

#![forbid(unsafe_code)]

use std::fmt::Write;

use serde_json::{Map, Value};

const HEX_UPPER: &[u8; 16] = b"0123456789ABCDEF";

/// Match Python's `str.isspace()` (Unicode whitespace plus `\x1c`..=`\x1f` and `\x85`).
#[inline]
pub fn py_is_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}' | '\u{0085}')
}

/// Match Python's `str.strip()`.
#[inline]
pub fn py_trim(s: &str) -> &str {
    s.trim_matches(py_is_space)
}

/// Match Python's `str.lstrip()`.
#[inline]
pub fn py_trim_start(s: &str) -> &str {
    s.trim_start_matches(py_is_space)
}

/// Match Python's `str.rstrip()`.
#[inline]
pub fn py_trim_end(s: &str) -> &str {
    s.trim_end_matches(py_is_space)
}

/// Format a string with Python's `repr()` quoting rules into `out`.
pub fn py_str_repr(s: &str, out: &mut String) {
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
                let _ = write!(out, "\\x{:02x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
}

/// Format a `serde_json::Value` with Python's `repr()` rules into `out`.
pub fn py_repr_into(value: &Value, out: &mut String) {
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

/// Match Python's `str(value or "")` on JSON-decoded values.
pub fn py_str_or_empty(value: &Value) -> String {
    match value {
        Value::Null | Value::Bool(false) => String::new(),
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

/// Decode a single ASCII hexadecimal nibble.
#[inline]
pub fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

/// Exact equivalent of `urllib.parse.unquote(s)` (UTF-8 with replacement).
pub fn percent_decode(s: &str) -> String {
    if !s.contains('%') {
        return s.to_string();
    }
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2]))
        {
            out.push((hi << 4) | lo);
            i += 3;
            continue;
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Exact equivalent of `urllib.parse.quote(s, safe="-._~")`.
pub fn percent_encode(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for &b in s.as_bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            out.push(b as char);
        } else {
            out.push('%');
            out.push(HEX_UPPER[(b >> 4) as usize] as char);
            out.push(HEX_UPPER[(b & 0x0f) as usize] as char);
        }
    }
    out
}

fn sentinel_tag(map: &Map<String, Value>) -> Option<(&str, &Value)> {
    if map.len() != 1 {
        return None;
    }
    let (k, v) = map.iter().next()?;
    matches!(
        k.as_str(),
        "$undefined" | "$num" | "$int" | "$tuple" | "$set" | "$bytes" | "$dict" | "$repr"
    )
    .then_some((k.as_str(), v))
}

/// Python truthiness over JSON / `pyconv` bridge values (including `$num`/`$tuple`/etc. tags).
pub fn is_py_value_truthy(v: &Value) -> bool {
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
        Value::Object(m) => match sentinel_tag(m) {
            Some(("$undefined", _)) => false,
            Some(("$num", inner)) => inner.as_str() != Some("-0"),
            Some(("$int", inner)) => inner.as_str().is_some_and(|s| s != "0"),
            Some(("$tuple" | "$set" | "$bytes" | "$dict", inner)) => {
                inner.as_array().is_some_and(|a| !a.is_empty())
            }
            Some(_) => true,
            None => !m.is_empty(),
        },
    }
}

fn py_repr_bridge_val(v: &Value) -> String {
    match v {
        Value::String(s) => {
            let mut out = String::with_capacity(s.len() + 2);
            py_str_repr(s, &mut out);
            out
        }
        _ => py_str_bridge_val(v),
    }
}

/// Python `str(v)` over JSON / `pyconv` bridge values.
pub fn py_str_bridge_val(v: &Value) -> String {
    match v {
        Value::Null => "None".to_string(),
        Value::Bool(true) => "True".to_string(),
        Value::Bool(false) => "False".to_string(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => s.clone(),
        Value::Array(arr) => format!(
            "[{}]",
            arr.iter()
                .map(py_repr_bridge_val)
                .collect::<Vec<_>>()
                .join(", ")
        ),
        Value::Object(map) => {
            if let Some((tag, inner)) = sentinel_tag(map) {
                return match tag {
                    "$undefined" => "None".to_string(),
                    "$int" | "$repr" => inner.as_str().unwrap_or("").to_string(),
                    "$num" => match inner.as_str().unwrap_or("") {
                        "NaN" => "nan".to_string(),
                        "Infinity" => "inf".to_string(),
                        "-Infinity" => "-inf".to_string(),
                        "-0" => "-0.0".to_string(),
                        other => other.to_string(),
                    },
                    "$tuple" => {
                        let items = inner.as_array().cloned().unwrap_or_default();
                        if items.len() == 1 {
                            format!("({},)", py_repr_bridge_val(&items[0]))
                        } else {
                            format!(
                                "({})",
                                items
                                    .iter()
                                    .map(py_repr_bridge_val)
                                    .collect::<Vec<_>>()
                                    .join(", ")
                            )
                        }
                    }
                    "$set" => {
                        let items = inner.as_array().cloned().unwrap_or_default();
                        if items.is_empty() {
                            "set()".to_string()
                        } else {
                            format!(
                                "{{{}}}",
                                items
                                    .iter()
                                    .map(py_repr_bridge_val)
                                    .collect::<Vec<_>>()
                                    .join(", ")
                            )
                        }
                    }
                    "$bytes" => {
                        let mut out = String::from("b'");
                        if let Some(arr) = inner.as_array() {
                            for b in arr.iter().filter_map(Value::as_u64) {
                                match b as u8 {
                                    b'\\' => out.push_str("\\\\"),
                                    b'\'' => out.push_str("\\'"),
                                    b'\n' => out.push_str("\\n"),
                                    b'\r' => out.push_str("\\r"),
                                    b'\t' => out.push_str("\\t"),
                                    c @ 0x20..=0x7e => out.push(c as char),
                                    c => {
                                        let _ = write!(out, "\\x{c:02x}");
                                    }
                                }
                            }
                        }
                        out.push('\'');
                        out
                    }
                    "$dict" => {
                        let rendered = inner
                            .as_array()
                            .into_iter()
                            .flatten()
                            .filter_map(Value::as_array)
                            .filter(|p| p.len() == 2)
                            .map(|p| {
                                format!(
                                    "{}: {}",
                                    py_repr_bridge_val(&p[0]),
                                    py_repr_bridge_val(&p[1])
                                )
                            })
                            .collect::<Vec<_>>()
                            .join(", ");
                        format!("{{{rendered}}}")
                    }
                    _ => String::new(),
                };
            }
            format!(
                "{{{}}}",
                map.iter()
                    .map(|(k, val)| {
                        let mut key_repr = String::with_capacity(k.len() + 2);
                        py_str_repr(k, &mut key_repr);
                        format!("{key_repr}: {}", py_repr_bridge_val(val))
                    })
                    .collect::<Vec<_>>()
                    .join(", ")
            )
        }
    }
}

fn write_py_json(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => {
            if let Ok(encoded) = serde_json::to_string(s) {
                out.push_str(&encoded);
            }
        }
        Value::Array(arr) => {
            out.push('[');
            for (idx, item) in arr.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                write_py_json(item, out);
            }
            out.push(']');
        }
        Value::Object(map) => {
            if sentinel_tag(map).is_some() {
                if let Ok(encoded) = serde_json::to_string(&py_str_bridge_val(v)) {
                    out.push_str(&encoded);
                }
                return;
            }
            out.push('{');
            for (idx, (k, val)) in map.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                if let Ok(encoded) = serde_json::to_string(k) {
                    out.push_str(&encoded);
                }
                out.push_str(": ");
                write_py_json(val, out);
            }
            out.push('}');
        }
    }
}

fn as_plain_py_dict(v: &Value) -> Option<&Map<String, Value>> {
    let Value::Object(map) = v else {
        return None;
    };
    sentinel_tag(map).is_none().then_some(map)
}

/// Shared Rust implementation of `sms_tool/kernel/error_classification.py::error_text`.
pub fn error_text_from_value(value: &Value) -> String {
    if let Some(map) = as_plain_py_dict(value) {
        let mut parts: Vec<String> = Vec::new();
        for key in [
            "error",
            "error_code",
            "message",
            "body",
            "status",
            "scan_status",
            "quota_status",
        ] {
            if let Some(item) = map.get(key)
                && is_py_value_truthy(item)
            {
                parts.push(py_str_bridge_val(item));
            }
        }
        for key in ["refresh", "oauth", "relogin", "token_probe"] {
            if let Some(item) = map.get(key)
                && (as_plain_py_dict(item).is_some()
                    || matches!(item, Value::Object(m) if matches!(sentinel_tag(m), Some(("$dict", _)))))
            {
                parts.push(error_text_from_value(item));
            }
        }
        if parts.is_empty() {
            let mut dumped = String::new();
            write_py_json(value, &mut dumped);
            parts.push(dumped.chars().take(1000).collect());
        }
        return parts.join(" ").to_lowercase();
    }
    if let Value::Object(map) = value
        && let Some(("$dict", inner)) = sentinel_tag(map)
    {
        if inner.as_array().is_none_or(Vec::is_empty) {
            return "{}".to_string();
        }
        return py_str_bridge_val(value)
            .chars()
            .take(1000)
            .collect::<String>()
            .to_lowercase();
    }
    if is_py_value_truthy(value) {
        py_str_bridge_val(value).to_lowercase()
    } else {
        String::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn py_whitespace_and_percent_helpers() {
        assert_eq!(py_trim("\u{001f} hi \u{0085}"), "hi");
        assert_eq!(percent_decode("u%401%3A2"), "u@1:2");
        assert_eq!(percent_encode("u@1:2"), "u%401%3A2");
        assert_eq!(py_str_or_empty(&json!(null)), "");
        assert_eq!(py_str_or_empty(&json!(false)), "");
        assert_eq!(py_str_or_empty(&json!(true)), "True");
        assert_eq!(py_str_or_empty(&json!(0)), "");
        assert_eq!(py_str_or_empty(&json!(42)), "42");
    }
}
