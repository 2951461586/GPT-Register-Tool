//! Rust port of `_interleave_proxy_endpoints` and `_interleave_by_exit_ip`
//! in `sms_tool/registration/batch_runner.py`.

#![forbid(unsafe_code)]

use std::collections::{HashMap, HashSet};

use serde_json::Value;

fn is_py_ws(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\x1c'..='\x1f' | '\u{0085}')
}

fn py_type_name(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Number(n) => {
            if n.is_f64() && n.as_i64().is_none() && n.as_u64().is_none() {
                "float"
            } else {
                "int"
            }
        }
        Value::String(_) => "str",
        Value::Array(_) => "list",
        Value::Object(m) if m.len() == 1 => {
            if m.contains_key("$tuple") {
                "tuple"
            } else if m.contains_key("$set") {
                "set"
            } else if m.contains_key("$bytes") {
                "bytes"
            } else if m.contains_key("$int") {
                "int"
            } else if m.contains_key("$num") {
                "float"
            } else if m.contains_key("$undefined") {
                "NoneType"
            } else {
                "dict"
            }
        }
        Value::Object(_) => "dict",
    }
}

fn py_val_to_str(v: &Value) -> String {
    match v {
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
        other => other.to_string(),
    }
}

fn parse_host_port(raw: &str) -> Result<(String, u16), String> {
    let trimmed = raw.trim_start_matches(|c: char| (c as u32) <= 0x20);
    let cleaned: String = trimmed
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let s = cleaned.as_str();

    let rest = if let Some(idx) = s.find(':') {
        let cand = &s[..idx];
        let valid_scheme = !cand.is_empty()
            && cand.as_bytes()[0].is_ascii_alphabetic()
            && cand
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'));
        if valid_scheme { &s[idx + 1..] } else { s }
    } else {
        s
    };

    let before_frag = rest.split_once('#').map_or(rest, |(a, _)| a);
    let before_query = before_frag.split_once('?').map_or(before_frag, |(a, _)| a);
    let netloc = if let Some(after) = before_query.strip_prefix("//") {
        match after.find('/') {
            Some(pos) => &after[..pos],
            None => after,
        }
    } else {
        ""
    };

    if netloc.is_empty() {
        return Ok((String::new(), 0));
    }

    let hostinfo = match netloc.rfind('@') {
        Some(pos) => &netloc[pos + 1..],
        None => netloc,
    };

    if (hostinfo.contains('[') && !hostinfo.contains(']'))
        || (hostinfo.contains(']') && !hostinfo.contains('['))
    {
        return Err("ValueError: Invalid IPv6 URL".to_string());
    }

    let (hostname, port_str) = if let Some(after_open) = hostinfo.strip_prefix('[') {
        let Some(close) = after_open.find(']') else {
            return Err("ValueError: Invalid IPv6 URL".to_string());
        };
        let host = &after_open[..close];
        let ip_part = host.split('%').next().unwrap_or(host);
        if ip_part.parse::<std::net::Ipv6Addr>().is_err() {
            return Err(format!(
                "ValueError: {host:?} does not appear to be an IPv4 or IPv6 address"
            ));
        }
        let tail = &after_open[close + 1..];
        let port = tail.strip_prefix(':').unwrap_or("");
        (host.to_lowercase(), port)
    } else if hostinfo.contains('[') || hostinfo.contains(']') {
        return Err("ValueError: Invalid IPv6 URL".to_string());
    } else if let Some((h, p)) = hostinfo.split_once(':') {
        (h.to_lowercase(), p)
    } else {
        (hostinfo.to_lowercase(), "")
    };

    let port = if port_str.is_empty() {
        0u16
    } else if port_str.bytes().all(|b| b.is_ascii_digit()) {
        match port_str.parse::<u32>() {
            Ok(v) if v <= 65535 => v as u16,
            _ => {
                return Err(format!(
                    "ValueError: Port out of range 0-65535: {port_str:?}"
                ));
            }
        }
    } else {
        return Err(format!(
            "ValueError: Port could not be cast to integer value as {port_str:?}"
        ));
    };

    Ok((hostname, port))
}

fn endpoint_group_str(raw: &str) -> Result<String, String> {
    let (host, port) = parse_host_port(raw)?;
    Ok(format!("{host}:{port}"))
}

fn round_robin_groups(groups: &[Vec<String>], total: usize) -> Vec<String> {
    let mut ordered: Vec<String> = Vec::with_capacity(total);
    let mut round = 0usize;
    loop {
        let mut added = false;
        for group in groups {
            if let Some(proxy) = group.get(round) {
                ordered.push(proxy.clone());
                added = true;
            }
        }
        if !added {
            break;
        }
        round += 1;
    }
    ordered
}

pub(crate) fn interleave_by_exit_ip_vec(
    proxies: Vec<String>,
    exit_ips: &HashMap<String, String>,
) -> Vec<String> {
    if proxies.len() <= 1 || exit_ips.is_empty() {
        return proxies;
    }
    let mut group_idx: HashMap<String, usize> = HashMap::with_capacity(proxies.len());
    let mut groups: Vec<Vec<String>> = Vec::new();
    for (idx, proxy) in proxies.iter().enumerate() {
        let ip_trimmed = exit_ips.get(proxy).map_or("", |s| s.trim_matches(is_py_ws));
        let key = if ip_trimmed.is_empty() {
            format!("__unmeasured_{idx}")
        } else {
            ip_trimmed.to_string()
        };
        if let Some(&g_idx) = group_idx.get(&key) {
            groups[g_idx].push(proxy.clone());
        } else {
            group_idx.insert(key, groups.len());
            groups.push(vec![proxy.clone()]);
        }
    }
    if groups.len() == proxies.len() {
        return proxies;
    }
    round_robin_groups(&groups, proxies.len())
}

/// Port of `_interleave_proxy_endpoints` (`sms_tool/registration/batch_runner.py`).
pub fn _interleave_proxy_endpoints(proxies: Vec<String>) -> Result<Vec<String>, String> {
    if proxies.is_empty() {
        return Ok(Vec::new());
    }
    let mut seen: HashSet<String> = HashSet::with_capacity(proxies.len());
    let mut unique: Vec<String> = Vec::with_capacity(proxies.len());
    for item in proxies {
        if seen.insert(item.clone()) {
            unique.push(item);
        }
    }

    let mut group_idx: HashMap<String, usize> = HashMap::new();
    let mut groups: Vec<Vec<String>> = Vec::new();
    for proxy in &unique {
        let key = endpoint_group_str(proxy)?;
        if let Some(&idx) = group_idx.get(&key) {
            groups[idx].push(proxy.clone());
        } else {
            group_idx.insert(key, groups.len());
            groups.push(vec![proxy.clone()]);
        }
    }

    if groups.len() <= 1 {
        return Ok(unique);
    }
    Ok(round_robin_groups(&groups, unique.len()))
}

/// Port of `_interleave_by_exit_ip` (`sms_tool/registration/batch_runner.py`).
pub fn _interleave_by_exit_ip(
    proxies: Vec<String>,
    exit_ips: serde_json::Value,
) -> Result<Vec<String>, String> {
    if proxies.len() <= 1 {
        return Ok(proxies);
    }
    match exit_ips {
        Value::Null | Value::Bool(false) => Ok(proxies),
        Value::Number(ref n)
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) =>
        {
            Ok(proxies)
        }
        Value::String(ref s) if s.is_empty() => Ok(proxies),
        Value::Array(ref a) if a.is_empty() => Ok(proxies),
        Value::Object(map) => {
            if map.len() == 1
                && (map.contains_key("$tuple")
                    || map.contains_key("$set")
                    || map.contains_key("$bytes")
                    || map.contains_key("$int")
                    || map.contains_key("$num")
                    || map.contains_key("$undefined")
                    || map.contains_key("$repr"))
            {
                let tname = py_type_name(&Value::Object(map));
                if tname == "NoneType" {
                    return Ok(proxies);
                }
                return Err(format!(
                    "AttributeError: '{tname}' object has no attribute 'get'"
                ));
            }
            if map.is_empty() {
                return Ok(proxies);
            }
            let mut str_map: HashMap<String, String> = HashMap::with_capacity(map.len());
            for (k, v) in map {
                str_map.insert(k, py_val_to_str(&v));
            }
            Ok(interleave_by_exit_ip_vec(proxies, &str_map))
        }
        other => Err(format!(
            "AttributeError: '{}' object has no attribute 'get'",
            py_type_name(&other)
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn interleaves_endpoints_and_exit_ips() {
        let input = vec![
            "http://u1:p@a.synth.invalid:8080".to_string(),
            "http://u2:p@a.synth.invalid:8080".to_string(),
            "http://u3:p@b.synth.invalid:9090".to_string(),
        ];
        assert_eq!(
            _interleave_proxy_endpoints(input.clone()).unwrap(),
            vec![
                "http://u1:p@a.synth.invalid:8080",
                "http://u3:p@b.synth.invalid:9090",
                "http://u2:p@a.synth.invalid:8080",
            ]
        );
        let exit_ips = json!({
            "http://u1:p@a.synth.invalid:8080": "198.51.100.1",
            "http://u2:p@a.synth.invalid:8080": "198.51.100.1",
            "http://u3:p@b.synth.invalid:9090": "198.51.100.2",
        });
        assert_eq!(
            _interleave_by_exit_ip(input, exit_ips).unwrap(),
            vec![
                "http://u1:p@a.synth.invalid:8080",
                "http://u3:p@b.synth.invalid:9090",
                "http://u2:p@a.synth.invalid:8080",
            ]
        );
    }
}
