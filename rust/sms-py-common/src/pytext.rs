//! Shared Python-compatible whitespace, repr/stringification, and percent-encoding helpers.

#![forbid(unsafe_code)]

use std::fmt::Write;

use serde_json::Value;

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
