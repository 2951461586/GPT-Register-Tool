//! Rust port of `sanitize_text`, `sanitize_log_text`, and `sanitize`
//! from `sms_tool/kernel/sanitizer.py`, reading rules from `sensitive_policy.json`.

#![forbid(unsafe_code)]

use std::borrow::Cow;
use std::fmt::Write as _;

use serde_json::{Map, Number, Value};
use sms_py_common::sanitize::{CompiledPolicy, compiled_policy};

fn fmt_num(n: &Number) -> String {
    if let Some(i) = n.as_i64() {
        return i.to_string();
    }
    if let Some(u) = n.as_u64() {
        return u.to_string();
    }
    let Some(x) = n.as_f64() else {
        return n.to_string();
    };
    if x.is_nan() {
        return "nan".into();
    }
    if x.is_infinite() {
        return if x.is_sign_positive() { "inf" } else { "-inf" }.into();
    }
    if x == 0.0 {
        return if x.is_sign_negative() { "-0.0" } else { "0.0" }.into();
    }
    if !(1e-4..1e16).contains(&x.abs()) {
        let s = format!("{x:e}");
        if let Some((m, e)) = s.split_once('e')
            && let Ok(p) = e.parse::<i32>()
        {
            return format!("{m}e{}{:02}", if p < 0 { '-' } else { '+' }, p.abs());
        }
        return s;
    }
    let s = x.to_string();
    if s.contains(['.', 'e', 'E']) {
        s
    } else {
        format!("{s}.0")
    }
}

fn write_py_str(s: &str, out: &mut String) {
    let q = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    out.push(q);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == q => {
                out.push('\\');
                out.push(q);
            }
            c if (c as u32) < 0x20 || (c as u32) == 0x7f => {
                let _ = write!(out, "\\x{:02x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push(q);
}

fn write_seq(items: &[Value], open: char, close: char, trail_one: bool, out: &mut String) {
    out.push(open);
    for (i, v) in items.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_py_repr(v, out);
    }
    if trail_one && items.len() == 1 {
        out.push(',');
    }
    out.push(close);
}

fn write_py_repr(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("None"),
        Value::Bool(b) => out.push_str(if *b { "True" } else { "False" }),
        Value::Number(n) => out.push_str(&fmt_num(n)),
        Value::String(s) => write_py_str(s, out),
        Value::Array(items) => write_seq(items, '[', ']', false, out),
        Value::Object(map) => {
            if map.len() == 1
                && let Some((k, inner)) = map.iter().next()
                && write_marker(k, inner, out)
            {
                return;
            }
            out.push('{');
            for (i, (k, val)) in map.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                write_py_str(k, out);
                out.push_str(": ");
                write_py_repr(val, out);
            }
            out.push('}');
        }
    }
}

fn write_marker(key: &str, inner: &Value, out: &mut String) -> bool {
    match (key, inner) {
        ("$num", Value::String(t)) => match t.as_str() {
            "NaN" => out.push_str("nan"),
            "Infinity" => out.push_str("inf"),
            "-Infinity" => out.push_str("-inf"),
            "-0" => out.push_str("-0.0"),
            _ => return false,
        },
        ("$int", Value::String(s)) => out.push_str(s),
        ("$tuple", Value::Array(a)) => write_seq(a, '(', ')', true, out),
        ("$set", Value::Array(a)) if a.is_empty() => out.push_str("set()"),
        ("$set", Value::Array(a)) => write_seq(a, '{', '}', false, out),
        ("$bytes", Value::Array(a)) => {
            out.push_str("b'");
            for b in a.iter().map(|v| v.as_u64().unwrap_or(0) as u8) {
                if matches!(b, 0x20..=0x7e) && !matches!(b, b'\\' | b'\'') {
                    out.push(b as char);
                } else {
                    let esc = match b {
                        b'\\' => r"\\",
                        b'\'' => r"\'",
                        b'\n' => r"\n",
                        b'\r' => r"\r",
                        b'\t' => r"\t",
                        _ => "",
                    };
                    if esc.is_empty() {
                        let _ = write!(out, "\\x{b:02x}");
                    } else {
                        out.push_str(esc);
                    }
                }
            }
            out.push('\'');
        }
        ("$dict", Value::Array(pairs)) => {
            out.push('{');
            for (i, pair) in pairs.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                if let Some(kv) = pair.as_array()
                    && kv.len() == 2
                {
                    write_py_repr(&kv[0], out);
                    out.push_str(": ");
                    write_py_repr(&kv[1], out);
                }
            }
            out.push('}');
        }
        _ => return false,
    }
    true
}

fn py_str(v: &Value) -> String {
    match v {
        Value::String(s) => s.clone(),
        other => {
            let mut out = String::new();
            write_py_repr(other, &mut out);
            out
        }
    }
}

fn py_str_or_empty(v: Value) -> String {
    match v {
        Value::String(s) => s,
        Value::Null | Value::Bool(false) => String::new(),
        Value::Bool(true) => "True".into(),
        Value::Number(n)
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) =>
        {
            String::new()
        }
        Value::Number(n) => fmt_num(&n),
        Value::Array(ref a) if a.is_empty() => String::new(),
        Value::Object(ref m) if m.is_empty() => String::new(),
        Value::Object(ref m) if m.len() == 1 => {
            let falsy = m.iter().next().is_some_and(|(k, x)| match k.as_str() {
                "$num" => x.as_str() == Some("-0"),
                "$int" => x.as_str() == Some("0"),
                "$tuple" | "$set" | "$bytes" | "$dict" => x.as_array().is_some_and(Vec::is_empty),
                _ => false,
            });
            if falsy { String::new() } else { py_str(&v) }
        }
        other => py_str(&other),
    }
}

fn sanitize_value(value: Value, key: &str, path: &str, policy: &CompiledPolicy) -> Value {
    let lowered = key.to_lowercase();
    let cur_path: Cow<'_, str> = match (path.is_empty(), lowered.is_empty()) {
        (true, _) => Cow::Borrowed(&lowered),
        (false, true) => Cow::Owned(format!("{path}.")),
        (false, false) => Cow::Owned(format!("{path}.{lowered}")),
    };
    if policy.is_sensitive_key(&lowered, &cur_path) {
        return match value {
            Value::Null => Value::Null,
            Value::String(ref s) if s.is_empty() => value,
            _ => Value::String(policy.redacted.clone()),
        };
    }
    match value {
        Value::String(s) => Value::String(policy.sanitize_string(s)),
        Value::Array(items) => Value::Array(
            items
                .into_iter()
                .map(|x| sanitize_value(x, "", path, policy))
                .collect(),
        ),
        Value::Object(map) => sanitize_object(map, path, &cur_path, policy),
        other => other,
    }
}

fn sanitize_object(
    map: Map<String, Value>,
    path: &str,
    cur_path: &str,
    policy: &CompiledPolicy,
) -> Value {
    if map.len() == 1
        && let Some((k, _)) = map.iter().next()
    {
        match k.as_str() {
            "$num" | "$int" | "$set" | "$bytes" => return Value::Object(map),
            "$tuple" => {
                if let Some((_, Value::Array(items))) = map.into_iter().next() {
                    return Value::Array(
                        items
                            .into_iter()
                            .map(|x| sanitize_value(x, "", path, policy))
                            .collect(),
                    );
                }
                return Value::Array(Vec::new());
            }
            "$dict" => {
                let mut out = Map::new();
                if let Some((_, Value::Array(pairs))) = map.into_iter().next() {
                    for pair in pairs {
                        if let Value::Array(mut kv) = pair
                            && kv.len() == 2
                        {
                            let v = kv.pop().unwrap_or(Value::Null);
                            let ks = py_str(&kv.pop().unwrap_or(Value::Null));
                            out.insert(ks.clone(), sanitize_value(v, &ks, cur_path, policy));
                        }
                    }
                }
                return Value::Object(out);
            }
            _ => {}
        }
    }
    let mut out = Map::with_capacity(map.len());
    for (k, v) in map {
        let sv = sanitize_value(v, &k, cur_path, policy);
        out.insert(k, sv);
    }
    Value::Object(out)
}

/// Port of `sanitize_text` (`sms_tool/kernel/sanitizer.py:75`).
pub fn sanitize_text(value: serde_json::Value) -> Result<String, String> {
    Ok(compiled_policy()?.sanitize_string(py_str_or_empty(value)))
}

/// Port of `sanitize_log_text` (`sms_tool/kernel/sanitizer.py:82`).
pub fn sanitize_log_text(value: serde_json::Value) -> Result<String, String> {
    Ok(compiled_policy()?.sanitize_log_string(py_str_or_empty(value)))
}

/// Port of `sanitize` (`sms_tool/kernel/sanitizer.py:147`).
pub fn sanitize(
    value: serde_json::Value,
    key: Option<String>,
    path: Option<String>,
) -> Result<serde_json::Value, String> {
    let k = key.as_deref().unwrap_or("");
    let p = path.as_deref().unwrap_or("");
    Ok(sanitize_value(value, k, p, compiled_policy()?))
}

/// Port of `sanitize_command_args` (`sms_tool/kernel/sanitizer.py:221`).
pub fn sanitize_command_args(args: Vec<String>) -> Result<Vec<String>, String> {
    let policy = compiled_policy()?;
    let mut output: Vec<String> = Vec::with_capacity(args.len());
    let mut index = 0usize;
    while index < args.len() {
        let value = &args[index];
        let (option, has_sep) = match value.find('=') {
            Some(pos) => (&value[..pos], true),
            None => (value.as_str(), false),
        };
        if policy.is_sensitive_option(&option.to_lowercase()) {
            if has_sep {
                output.push(format!("{option}={}", policy.redacted));
            } else {
                output.push(option.to_string());
                if index + 1 < args.len() {
                    output.push(policy.redacted.clone());
                    index += 1;
                }
            }
        } else {
            output.push(policy.sanitize_string(value.clone()));
        }
        index += 1;
    }
    Ok(output)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn redacts_text_log_and_nested_values() {
        let a = sanitize_log_text(json!("user.name@example.com http://a:p@ss@h:80")).expect("log");
        assert_eq!(a, "us***@example.com http://[REDACTED]@h:80");
        assert_eq!(
            sanitize_log_text(json!("a@b.co1@c.com")).expect("lb"),
            "a***@b.co1@c.com"
        );
        let ws = sanitize_text(json!("http://u:p\x1f@h:80 Bearer\x1ftok")).expect("ws");
        assert_eq!(ws, "http://u:p\x1f@h:80 Bearer\x1f[REDACTED]");
        let input = json!({"access_token": "s", "token_count": 5, "proxy_affinity": {"session_id": "N1"}, "other": {"session_id": "S"}});
        let want = json!({"access_token": "[REDACTED]", "token_count": 5, "proxy_affinity": {"session_id": "N1"}, "other": {"session_id": "[REDACTED]"}});
        assert_eq!(sanitize(input, None, None).expect("san"), want);
    }
}
