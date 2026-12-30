//! Rust port of lane pool resolution, affinity matching, and legacy mailbox
//! proxy candidate assembly in `sms_tool/proxy/routing.py`.

#![forbid(unsafe_code)]

use serde_json::{Map, Value, json};

use crate::units::normalize_proxy_url::port::normalize_proxy_url_batch;
use sms_py_common::pytext::{is_py_value_truthy, py_str_bridge_val, py_trim};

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

/// Per-lane key aliases, in lookup order. `health_proxies` wins over `proxy`.
fn lane_pool_aliases(lane: &str) -> Vec<&'static str> {
    match lane {
        "browser_registration" => vec!["browser_pool", "browser_registration_pool"],
        "protocol_registration" => vec!["protocol_pool", "protocol_registration_pool"],
        "liveness" => vec!["liveness_pool", "quota_pool", "liveness"],
        "relogin" => vec!["relogin_pool", "relogin", "liveness_pool", "liveness"],
        "promotion" => vec!["promotion_pool", "promotion"],
        "health_browser" => vec!["browser_pool", "browser", "browser_verification_pool"],
        _ => Vec::new(),
    }
}

/// The pool `lane` declares under its own keys, with no fallback chain.
fn declared_lane_pool(config: &Value, lane: &str) -> Result<Vec<String>, String> {
    if let Some(canonical) = canonical_lane_pool(config, lane)?
        && !canonical.is_empty()
    {
        return Ok(canonical);
    }
    let config_map = as_map(config);
    let proxy = section(config_map, "proxy");
    let health = section(config_map, "account_health");
    let health_proxies = section(health, "proxies");
    let aliased = lane_pool_aliases(lane);
    let keys: Vec<&str> = if aliased.is_empty() {
        vec![lane]
    } else {
        aliased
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
    Ok(Vec::new())
}

/// Port of `proxy_pool_for` (`sms_tool/proxy/routing.py:88`).
pub fn proxy_pool_for(config: &Value, lane: &str) -> Result<Vec<String>, String> {
    let declared = declared_lane_pool(config, lane)?;
    if !declared.is_empty() {
        return Ok(declared);
    }
    let config_map = as_map(config);
    let proxy = section(config_map, "proxy");
    let health = section(config_map, "account_health");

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
        if lane != "health_browser" {
            // The protocol-registration lane owns the signup egress the health
            // lanes reuse (operator decision 2026-08-29). Reading its declared
            // pool here keeps liveness_pool / promotion_pool from restating the
            // same list a third time (2026-12-30: three keys, one value).
            let shared = declared_lane_pool(config, "protocol_registration")?;
            if !shared.is_empty() {
                return Ok(shared);
            }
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
