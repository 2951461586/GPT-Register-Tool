//! Rust port of `validate_browser_profile` (`sms_tool/browser/fingerprint_pool.py:565`).

#![forbid(unsafe_code)]

use serde_json::{Map, Value};

use sms_py_common::pytext::{
    is_py_value_truthy, py_repr_into, py_str_bridge_val, py_str_repr, py_trim,
};

const RANGES: [(&str, f64, f64, &str, &str); 5] = [
    ("screen_width", 640.0, 7680.0, "640", "7680"),
    ("screen_height", 480.0, 4320.0, "480", "4320"),
    ("hardware_concurrency", 1.0, 128.0, "1", "128"),
    ("device_memory", 1.0, 128.0, "1", "128"),
    ("device_pixel_ratio", 1.0, 4.0, "1.0", "4.0"),
];

fn as_plain_map(value: &Value) -> Option<&Map<String, Value>> {
    match value {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

fn parse_py_float(raw: &str) -> Option<f64> {
    let text = py_trim(raw);
    if text.is_empty() {
        return None;
    }
    if text.contains('_') {
        if text.starts_with('_') || text.ends_with('_') || text.contains("__") {
            return None;
        }
        let cleaned: String = text.chars().filter(|ch| *ch != '_').collect();
        return cleaned.parse::<f64>().ok();
    }
    text.parse::<f64>().ok()
}

fn py_float(value: &Value) -> Option<f64> {
    match value {
        Value::Bool(flag) => Some(if *flag { 1.0 } else { 0.0 }),
        Value::Number(number) => number.as_f64(),
        Value::String(text) => parse_py_float(text),
        Value::Object(map) if map.len() == 1 => {
            if let Some(inner) = map.get("$num").and_then(Value::as_str) {
                return Some(match inner {
                    "NaN" => f64::NAN,
                    "Infinity" => f64::INFINITY,
                    "-Infinity" => f64::NEG_INFINITY,
                    "-0" => -0.0,
                    other => other.parse::<f64>().unwrap_or(f64::NAN),
                });
            }
            if let Some(inner) = map.get("$int").and_then(Value::as_str) {
                return inner.parse::<f64>().ok();
            }
            None
        }
        _ => None,
    }
}

fn repr_of(value: &Value) -> String {
    let mut out = String::new();
    py_repr_into(value, &mut out);
    out
}

fn range_issue(
    profile: &Map<String, Value>,
    key: &str,
    lo: f64,
    hi: f64,
    lo_text: &str,
    hi_text: &str,
) -> Vec<String> {
    let Some(value) = profile.get(key) else {
        return Vec::new();
    };
    if value.is_null() {
        return Vec::new();
    }
    if let Value::String(text) = value
        && text.is_empty()
    {
        return Vec::new();
    }
    let Some(number) = py_float(value) else {
        return vec![format!("{key} must be numeric, got {}", repr_of(value))];
    };
    if !(lo <= number && number <= hi) {
        return vec![format!(
            "{key}={} is outside the plausible range [{lo_text}, {hi_text}]",
            repr_of(value)
        )];
    }
    Vec::new()
}

fn text_field(map: &Map<String, Value>, key: &str) -> String {
    match map.get(key) {
        Some(value) if is_py_value_truthy(value) => py_trim(&py_str_bridge_val(value)).to_string(),
        _ => String::new(),
    }
}

fn language_list(map: &Map<String, Value>) -> Result<Vec<String>, String> {
    let Some(raw) = map.get("navigator_languages") else {
        return Ok(Vec::new());
    };
    if !is_py_value_truthy(raw) {
        return Ok(Vec::new());
    }
    match raw {
        Value::Array(items) => Ok(items.iter().map(py_str_bridge_val).collect()),
        Value::String(text) => Ok(text.chars().map(|ch| ch.to_string()).collect()),
        Value::Object(inner) if inner.len() == 1 => {
            if let Some(tagged) = inner.get("$tuple").or_else(|| inner.get("$set")) {
                let items = tagged.as_array().cloned().unwrap_or_default();
                return Ok(items.iter().map(py_str_bridge_val).collect());
            }
            if inner.contains_key("$undefined") {
                return Ok(Vec::new());
            }
            Ok(inner.keys().cloned().collect())
        }
        Value::Object(inner) => Ok(inner.keys().cloned().collect()),
        _ => Err("TypeError: object is not iterable".to_string()),
    }
}

fn list_repr(items: &[String]) -> String {
    let mut out = String::from("[");
    for (idx, item) in items.iter().enumerate() {
        if idx > 0 {
            out.push_str(", ");
        }
        py_str_repr(item, &mut out);
    }
    out.push(']');
    out
}

/// Port of `validate_browser_profile` (`sms_tool/browser/fingerprint_pool.py:565`).
pub fn validate_browser_profile(profile: &Value) -> Result<Vec<String>, String> {
    let Some(map) = as_plain_map(profile) else {
        return Err("TypeError: profile must be a mapping".to_string());
    };
    let mut issues: Vec<String> = Vec::new();

    let language = text_field(map, "navigator_language");
    if language.is_empty() {
        issues.push("navigator_language must not be blank".to_string());
    }
    let languages = language_list(map)?;
    if languages.is_empty() {
        issues.push("navigator_languages must not be empty".to_string());
    } else if !language.is_empty() && !languages.contains(&language) {
        let mut language_repr = String::new();
        py_str_repr(&language, &mut language_repr);
        issues.push(format!(
            "navigator_language {language_repr} is not in navigator_languages {}",
            list_repr(&languages)
        ));
    }

    let accept_language = text_field(map, "accept_language");
    if accept_language.is_empty() {
        issues.push("accept_language must not be blank".to_string());
    } else if !language.is_empty()
        && !accept_language
            .to_lowercase()
            .starts_with(&language.to_lowercase())
    {
        let mut accept_repr = String::new();
        py_str_repr(&accept_language, &mut accept_repr);
        let mut language_repr = String::new();
        py_str_repr(&language, &mut language_repr);
        issues.push(format!(
            "accept_language {accept_repr} does not start with navigator_language {language_repr}"
        ));
    }

    let timezone = text_field(map, "timezone_iana");
    if timezone.is_empty() {
        issues.push("timezone_iana must not be blank".to_string());
    } else if !timezone.contains('/') {
        let mut timezone_repr = String::new();
        py_str_repr(&timezone, &mut timezone_repr);
        issues.push(format!(
            "timezone_iana {timezone_repr} is not an IANA name (expected Area/City)"
        ));
    }

    for (key, lo, hi, lo_text, hi_text) in RANGES {
        issues.extend(range_issue(map, key, lo, hi, lo_text, hi_text));
    }
    Ok(issues)
}
