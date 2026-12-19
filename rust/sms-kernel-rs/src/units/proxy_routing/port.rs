//! Rust port of lane pool resolution, affinity matching, and legacy mailbox
//! proxy candidate assembly in `sms_tool/proxy/routing.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;
use serde_json::{Map, Value, json};

use crate::units::normalize_proxy_url::port::{
    infer_region, normalize_proxy_url, normalize_proxy_url_batch,
};
use sms_py_common::proxy::{parse_split_port, py_urlsplit_parts};
use sms_py_common::pytext::{is_py_value_truthy, percent_decode, py_str_bridge_val, py_trim};

fn as_map(value: &Value) -> Option<&Map<String, Value>> {
    let Value::Object(map) = value else {
        return None;
    };
    if map.len() == 1 && map.keys().next().is_some_and(|key| key.starts_with('$')) {
        return None;
    }
    Some(map)
}

fn seq_items(value: &Value) -> Option<&Vec<Value>> {
    match value {
        Value::Array(items) => Some(items),
        Value::Object(map) if map.len() == 1 => map
            .get("$tuple")
            .or_else(|| map.get("$set"))
            .and_then(Value::as_array),
        _ => None,
    }
}

fn section<'a>(
    config: Option<&'a Map<String, Value>>,
    name: &str,
) -> Option<&'a Map<String, Value>> {
    config.and_then(|map| map.get(name)).and_then(as_map)
}

fn truthy_field<'a>(map: &'a Map<String, Value>, key: &str) -> Option<&'a Value> {
    map.get(key).filter(|value| is_py_value_truthy(value))
}

/// `re.split(r"[\r\n,;]+", text)` -- boundary empties are dropped by the
/// downstream `normalize_proxy_url_batch` anyway.
fn split_lane_text(text: &str) -> Vec<String> {
    let mut out = Vec::new();
    let mut current = String::new();
    for ch in text.chars() {
        if matches!(ch, '\r' | '\n' | ',' | ';') {
            if !current.is_empty() {
                out.push(std::mem::take(&mut current));
            }
        } else {
            current.push(ch);
        }
    }
    if !current.is_empty() {
        out.push(current);
    }
    out
}

fn parse_lane_value(value: Option<&Value>) -> Result<Vec<String>, String> {
    let mut items: Vec<String> = Vec::new();
    if let Some(v) = value {
        if let Value::String(text) = v {
            items.extend(split_lane_text(text));
        } else if let Some(seq) = seq_items(v) {
            for item in seq {
                let text = if is_py_value_truthy(item) {
                    py_str_bridge_val(item)
                } else {
                    String::new()
                };
                items.push(py_trim(&text).to_string());
            }
        }
    }
    normalize_proxy_url_batch(items, "http".to_string())
}

/// Port of `parse_lane_proxy_pool` (`sms_tool/proxy/routing.py:26`).
pub fn parse_lane_proxy_pool(value: &Value) -> Result<Vec<String>, String> {
    parse_lane_value(Some(value))
}

/// Port of `canonical_lane_pool` (`sms_tool/proxy/routing.py:36`).
pub fn canonical_lane_pool(config: &Value, lane: &str) -> Result<Option<Vec<String>>, String> {
    let proxy = section(as_map(config), "proxy");
    let lanes = section(proxy, "lanes");
    let Some(entry) = lanes.and_then(|map| map.get(lane)) else {
        return Ok(None);
    };
    if entry.is_null() {
        return Ok(None);
    }
    let values: Option<&Value> = if let Some(map) = as_map(entry) {
        truthy_field(map, "pool")
            .or_else(|| truthy_field(map, "proxies"))
            .or_else(|| truthy_field(map, "default"))
    } else {
        Some(entry)
    };
    let pool = parse_lane_value(values)?;
    Ok(if pool.is_empty() { None } else { Some(pool) })
}

/// Port of `canonical_payment_pools` (`sms_tool/proxy/routing.py:56`).
pub fn canonical_payment_pools(config: &Value) -> Result<Option<Value>, String> {
    let proxy = section(as_map(config), "proxy");
    let lanes = section(proxy, "lanes");
    let Some(entry) = lanes.and_then(|map| map.get("payment")) else {
        return Ok(None);
    };
    if entry.is_null() {
        return Ok(None);
    }
    let Some(map) = as_map(entry) else {
        let pool = parse_lane_value(Some(entry))?;
        if pool.is_empty() {
            return Ok(None);
        }
        let mut out = Map::new();
        out.insert("default".to_string(), json!(pool));
        return Ok(Some(Value::Object(out)));
    };
    let mut out = Map::new();
    if let Some(named) = map.get("pools").and_then(as_map) {
        for (name, values) in named {
            let pool = parse_lane_value(Some(values))?;
            if !pool.is_empty() {
                out.insert(name.clone(), json!(pool));
            }
        }
    }
    let default_value = truthy_field(map, "default").or_else(|| map.get("pool"));
    let default = parse_lane_value(default_value)?;
    if !default.is_empty() {
        out.insert("default".to_string(), json!(default));
    }
    Ok(if out.is_empty() {
        None
    } else {
        Some(Value::Object(out))
    })
}

/// Port of `proxy_pool_for` (`sms_tool/proxy/routing.py:88`).
pub fn proxy_pool_for(config: &Value, lane: &str) -> Result<Vec<String>, String> {
    if let Some(canonical) = canonical_lane_pool(config, lane)?
        && !canonical.is_empty()
    {
        return Ok(canonical);
    }
    let config_map = as_map(config);
    let proxy = section(config_map, "proxy");
    let health = section(config_map, "account_health");
    let health_proxies = section(health, "proxies");

    let aliased: &[&str] = match lane {
        "browser_registration" => &["browser_pool", "browser_registration_pool"],
        "protocol_registration" => &["protocol_pool", "protocol_registration_pool"],
        "liveness" => &["liveness_pool", "quota_pool", "liveness"],
        "relogin" => &["relogin_pool", "relogin", "liveness_pool", "liveness"],
        "promotion" => &["promotion_pool", "promotion"],
        "health_browser" => &["browser_pool", "browser", "browser_verification_pool"],
        _ => &[],
    };
    let keys: Vec<&str> = if aliased.is_empty() {
        vec![lane]
    } else {
        aliased.to_vec()
    };
    for key in keys {
        let values = parse_lane_value(health_proxies.and_then(|map| map.get(key)))?;
        if !values.is_empty() {
            return Ok(values);
        }
        let values = parse_lane_value(proxy.and_then(|map| map.get(key)))?;
        if !values.is_empty() {
            return Ok(values);
        }
    }

    let proxy_get = |key: &str| proxy.and_then(|map| map.get(key));
    let health_get = |key: &str| health.and_then(|map| map.get(key));

    if lane == "browser_registration" {
        let mut values = parse_lane_value(proxy_get("registration"))?;
        for item in parse_lane_value(proxy_get("pool"))? {
            if !values.contains(&item) {
                values.push(item);
            }
        }
        if !values.is_empty() {
            return Ok(values);
        }
        return parse_lane_value(proxy_get("default"));
    }
    if lane == "protocol_registration" {
        let mut values = parse_lane_value(proxy_get("protocol"))?;
        if values.is_empty() {
            values = parse_lane_value(proxy_get("registration"))?;
        }
        for item in parse_lane_value(proxy_get("pool"))? {
            if !values.contains(&item) {
                values.push(item);
            }
        }
        if !values.is_empty() {
            return Ok(values);
        }
        return parse_lane_value(proxy_get("default"));
    }
    if matches!(
        lane,
        "liveness" | "relogin" | "promotion" | "health_browser"
    ) {
        let values = parse_lane_value(health_get("proxy_pool"))?;
        if !values.is_empty() {
            return Ok(values);
        }
        let values = parse_lane_value(proxy_get("health"))?;
        if !values.is_empty() {
            return Ok(values);
        }
        let mut values = parse_lane_value(proxy_get("registration"))?;
        for item in parse_lane_value(proxy_get("pool"))? {
            if !values.contains(&item) {
                values.push(item);
            }
        }
        if !values.is_empty() {
            return Ok(values);
        }
        return parse_lane_value(proxy_get("default"));
    }
    Ok(Vec::new())
}

struct SessionRegexes {
    user_sid: FancyRegex,
    rola_sid: FancyRegex,
    kookeey_pw: Regex,
}

fn session_regexes() -> Result<&'static SessionRegexes, String> {
    static CACHE: OnceLock<Result<SessionRegexes, String>> = OnceLock::new();
    CACHE
        .get_or_init(|| {
            Ok(SessionRegexes {
                user_sid: FancyRegex::new(
                    r"(?i)(?:(?<=-sid-)|(?<=_sid_)|(?<=-sess-)|(?<=_sess-)|(?<=-sessid-)|(?<=_sessid_)|(?<=-session-)|(?<=_session_))[A-Za-z0-9]+(?=[_-]|\n?\z)",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                rola_sid: FancyRegex::new(
                    r"(?<=_)[A-Za-z0-9]+(?=-(?:region|geo|country)-[A-Za-z]{2}(?=[_:]|\n?\z))",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                kookeey_pw: Regex::new(
                    r"\A(?P<base>.+?)-(?P<cc>[A-Za-z]{2})-(?P<sid>[A-Za-z0-9]+)-(?P<ttl>\d+[smhd])\n?\z",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
            })
        })
        .as_ref()
        .map_err(Clone::clone)
}

fn session_parts(username: &str, password: &str) -> Result<(String, String), String> {
    let regexes = session_regexes()?;
    let username = percent_decode(username);
    let password = percent_decode(password);
    if let Some(found) = regexes
        .user_sid
        .find(&username)
        .map_err(|e| format!("RuntimeError: {e}"))?
    {
        return Ok(("username_sid".to_string(), found.as_str().to_string()));
    }
    if let Some(found) = regexes
        .rola_sid
        .find(&username)
        .map_err(|e| format!("RuntimeError: {e}"))?
    {
        return Ok(("rola_sid".to_string(), found.as_str().to_string()));
    }
    if let Some(caps) = regexes.kookeey_pw.captures(&password)
        && let Some(sid) = caps.name("sid")
    {
        return Ok(("password_sid".to_string(), sid.as_str().to_string()));
    }
    Ok((String::new(), String::new()))
}

/// Port of `proxy_affinity` (`sms_tool/proxy/routing.py:290`).
pub fn proxy_affinity(proxy: Option<String>, pool_index: i64) -> Result<Value, String> {
    let normalized = normalize_proxy_url(proxy, "http".to_string())?;
    if normalized.is_empty() {
        return Ok(Value::Object(Map::new()));
    }
    let parts = py_urlsplit_parts(&normalized)?;
    let port = parse_split_port(parts.raw_port.as_deref())?;
    let (session_kind, session_id) = session_parts(&parts.username, &parts.password)?;
    let scheme = if parts.scheme.is_empty() {
        "http".to_string()
    } else {
        parts.scheme.clone()
    };
    let host = parts.hostname.to_lowercase();
    let country = infer_region(normalized)?;
    let mut out = Map::new();
    out.insert(
        "pool_index".to_string(),
        json!(if pool_index >= 0 { pool_index } else { -1 }),
    );
    out.insert("scheme".to_string(), json!(scheme.to_lowercase()));
    out.insert("host".to_string(), json!(host));
    out.insert("port".to_string(), json!(port.map(i64::from).unwrap_or(0)));
    out.insert("country".to_string(), json!(country));
    out.insert("session_kind".to_string(), json!(session_kind));
    out.insert("session_id".to_string(), json!(session_id));
    Ok(Value::Object(out))
}

fn parse_py_int_str(raw: &str) -> Option<i64> {
    let text = py_trim(raw);
    if text.is_empty() {
        return None;
    }
    let (neg, body) = if let Some(rest) = text.strip_prefix('-') {
        (true, rest)
    } else if let Some(rest) = text.strip_prefix('+') {
        (false, rest)
    } else {
        (false, text)
    };
    if body.is_empty() || body.starts_with('_') || body.ends_with('_') || body.contains("__") {
        return None;
    }
    let mut digits = String::with_capacity(body.len());
    for ch in body.chars() {
        if ch == '_' {
            continue;
        }
        if !ch.is_ascii_digit() {
            return None;
        }
        digits.push(ch);
    }
    if digits.is_empty() {
        return None;
    }
    let text = if neg { format!("-{digits}") } else { digits };
    text.parse().ok()
}

fn as_py_int(value: Option<&Value>, default: i64) -> i64 {
    let Some(value) = value else {
        return default;
    };
    match value {
        Value::Null => default,
        Value::Bool(flag) => i64::from(*flag),
        Value::Number(number) => {
            if let Some(i) = number.as_i64() {
                i
            } else if let Some(u) = number.as_u64() {
                i64::try_from(u).unwrap_or(default)
            } else if let Some(f) = number.as_f64() {
                if f.is_finite() {
                    f.trunc() as i64
                } else {
                    default
                }
            } else {
                default
            }
        }
        Value::String(text) => parse_py_int_str(text).unwrap_or(default),
        _ => default,
    }
}

fn truthy_str(value: Option<&Value>, fallback: &str) -> String {
    match value {
        Some(v) if is_py_value_truthy(v) => py_str_bridge_val(v),
        _ => fallback.to_string(),
    }
}

/// Port of `_endpoint_matches` (`sms_tool/proxy/routing.py:346`).
pub fn endpoint_matches(proxy: &str, affinity: &Value) -> Result<bool, String> {
    if proxy.is_empty() {
        return Ok(false);
    }
    let parts = py_urlsplit_parts(proxy)?;
    let affinity_map = as_map(affinity);
    let scheme = if parts.scheme.is_empty() {
        "http"
    } else {
        parts.scheme.as_str()
    };
    let affinity_scheme =
        truthy_str(affinity_map.and_then(|map| map.get("scheme")), "http").to_lowercase();
    if scheme.to_lowercase() != affinity_scheme {
        return Ok(false);
    }
    let host = parts.hostname.to_lowercase();
    let affinity_host = truthy_str(affinity_map.and_then(|map| map.get("host")), "").to_lowercase();
    if host != affinity_host {
        return Ok(false);
    }
    let port = parse_split_port(parts.raw_port.as_deref())?;
    let port_value = port.map(i64::from).unwrap_or(0);
    let affinity_port = as_py_int(affinity_map.and_then(|map| map.get("port")), 0);
    Ok(port_value == affinity_port)
}

fn normalize_mailbox_proxy_raw(value: Option<&Value>) -> String {
    let text = match value {
        Some(v) if is_py_value_truthy(v) => py_str_bridge_val(v),
        _ => String::new(),
    };
    let proxy = py_trim(&text).to_string();
    if proxy.is_empty() {
        return String::new();
    }
    if proxy.contains("://") {
        proxy
    } else {
        format!("http://{proxy}")
    }
}

/// Port of `legacy_mailbox_proxy_candidates` (`sms_tool/proxy/routing.py:404`).
pub fn legacy_mailbox_proxy_candidates(
    config: &Value,
    operation_proxy: Option<&str>,
) -> Vec<String> {
    let config_map = as_map(config);
    let email_cfg = section(config_map, "email_registration");
    let proxy_cfg = section(config_map, "proxy");
    let remail_cfg = section(email_cfg, "remail");
    let configured_pool = [
        config_map.and_then(|map| map.get("mailbox_proxy_pool")),
        email_cfg.and_then(|map| map.get("mailbox_proxy_pool")),
        remail_cfg.and_then(|map| map.get("proxy_pool")),
    ]
    .into_iter()
    .flatten()
    .find(|value| is_py_value_truthy(value));

    let mut values: Vec<String> = Vec::new();
    let raw_parts: Vec<String> = if let Some(seq) = configured_pool.and_then(seq_items) {
        seq.iter()
            .map(|item| normalize_mailbox_proxy_raw(Some(item)))
            .collect()
    } else {
        let text = match configured_pool {
            Some(v) if is_py_value_truthy(v) => py_str_bridge_val(v),
            _ => String::new(),
        };
        split_lane_text(&text)
            .iter()
            .map(|part| normalize_mailbox_proxy_raw(Some(&Value::String(part.clone()))))
            .collect()
    };
    for normalized in raw_parts {
        if !normalized.is_empty() && !values.contains(&normalized) {
            values.push(normalized);
        }
    }

    let primary_raw = [
        config_map.and_then(|map| map.get("mailbox_proxy")),
        email_cfg.and_then(|map| map.get("mailbox_proxy")),
        proxy_cfg.and_then(|map| map.get("mailbox_proxy")),
        proxy_cfg.and_then(|map| map.get("mailbox")),
    ]
    .into_iter()
    .flatten()
    .find(|value| is_py_value_truthy(value));
    let primary = normalize_mailbox_proxy_raw(primary_raw);
    if !primary.is_empty() && !values.contains(&primary) {
        values.insert(0, primary);
    }

    let fallback_enabled =
        match email_cfg.and_then(|map| map.get("mailbox_proxy_fallback_to_operation_proxy")) {
            None => true,
            Some(Value::String(text)) => !matches!(
                py_trim(text).to_lowercase().as_str(),
                "0" | "false" | "no" | "off"
            ),
            Some(value) => is_py_value_truthy(value),
        };
    if fallback_enabled {
        let operation = normalize_mailbox_proxy_raw(
            operation_proxy
                .map(|text| Value::String(text.to_string()))
                .as_ref(),
        );
        if !operation.is_empty() && !values.contains(&operation) {
            values.push(operation);
        }
    }
    values
}
