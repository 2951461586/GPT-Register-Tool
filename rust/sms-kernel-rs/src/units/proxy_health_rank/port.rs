//! Rust port of `ProxyHealthTracker` keying and Laplace-smoothed ranking
//! from `sms_tool/proxy/health.py`.

#![forbid(unsafe_code)]

use std::collections::{HashMap, HashSet};

use serde_json::{Map, Value};
use sha2::{Digest, Sha256};

use crate::units::normalize_proxy_url::port::{py_urlsplit, strip_session_id};
use sms_py_common::pytext::py_trim;

const SMOOTHING_PRIOR: f64 = 1.0;
const DECAY_WINDOW_SECONDS: f64 = 86_400.0;

/// Parse `(hostname_lower, port_or_zero, username, password)` matching
/// `urllib.parse.urlsplit` + `ProxyHealthTracker._endpoint_key` / `key`.
fn split_endpoint_and_auth(proxy: &str) -> (String, u16, String, String) {
    if let Some(parsed) = py_urlsplit(proxy) {
        return (
            parsed.hostname,
            parsed.port.unwrap_or(0),
            parsed.username,
            parsed.password,
        );
    }
    // Fallback when port is non-numeric or out-of-range: Python's `urlsplit` still
    // succeeds and exposes `hostname`/`username`/`password`, while `parsed.port`
    // raises ValueError and `_endpoint_key` catches it to yield 0.
    let cleaned: String = proxy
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
        let split_at = after.find('/').unwrap_or(after.len());
        &after[..split_at]
    } else {
        ""
    };
    let (username, password, hostport) = if let Some((ui, hp)) = netloc.rsplit_once('@') {
        let (u, p) = ui.split_once(':').unwrap_or((ui, ""));
        (u.to_string(), p.to_string(), hp)
    } else {
        (String::new(), String::new(), netloc)
    };
    let hostname = if let Some(after_open) = hostport.strip_prefix('[') {
        after_open
            .find(']')
            .map_or_else(String::new, |close| after_open[..close].to_lowercase())
    } else if let Some((h, _)) = hostport.split_once(':') {
        h.to_lowercase()
    } else {
        hostport.to_lowercase()
    };
    (hostname, 0, username, password)
}

fn sha256_prefix10(text: &str) -> String {
    let digest = Sha256::digest(text.as_bytes());
    let mut out = String::with_capacity(10);
    for byte in &digest[..5] {
        use std::fmt::Write as _;
        let _ = write!(&mut out, "{byte:02x}");
    }
    out
}

fn endpoint_key_str(proxy: &str) -> String {
    let (host, port, _, _) = split_endpoint_and_auth(proxy);
    format!("{host}:{port}")
}

/// Port of `ProxyHealthTracker.key` (`sms_tool/proxy/health.py:49`).
pub fn proxy_health_key(proxy: String) -> String {
    key_str(&proxy)
}

fn key_str(proxy: &str) -> String {
    let (host, port, raw_user, raw_pass) = split_endpoint_and_auth(proxy);
    let base = format!("{host}:{port}");
    let username = py_trim(&raw_user);
    let password = py_trim(&raw_pass);
    if !username.is_empty() || !password.is_empty() {
        let cred_identity = if !password.is_empty() {
            format!("{username}:{password}")
        } else {
            username.to_string()
        };
        return format!("{base}#sid-{}", sha256_prefix10(&cred_identity));
    }
    base
}

/// Port of `ProxyHealthTracker.template_key` (`sms_tool/proxy/health.py:63`).
pub fn proxy_health_template_key(proxy: String) -> Result<String, String> {
    template_key_str(&proxy)
}

fn template_key_str(proxy: &str) -> Result<String, String> {
    let stripped = strip_session_id(proxy.to_string())?;
    let canonical = if stripped.is_empty() {
        proxy
    } else {
        stripped.as_str()
    };
    Ok(key_str(canonical))
}

fn json_f64(row: &Map<String, Value>, key: &str) -> f64 {
    match row.get(key) {
        Some(Value::Number(n)) => n.as_f64().unwrap_or(0.0),
        Some(Value::Bool(b)) => {
            if *b {
                1.0
            } else {
                0.0
            }
        }
        Some(Value::String(s)) => py_trim(s).parse::<f64>().unwrap_or(0.0),
        _ => 0.0,
    }
}

fn json_i64(row: &Map<String, Value>, key: &str) -> i64 {
    match row.get(key) {
        Some(Value::Number(n)) => {
            if let Some(i) = n.as_i64() {
                i
            } else if let Some(u) = n.as_u64() {
                u as i64
            } else if let Some(f) = n.as_f64() {
                f as i64
            } else {
                0
            }
        }
        Some(Value::Bool(b)) => i64::from(*b),
        Some(Value::String(s)) => py_trim(s).parse::<i64>().unwrap_or(0),
        _ => 0,
    }
}

/// Exact Python `// 2` (floor division toward -infinity).
#[inline]
fn py_floordiv_2(v: i64) -> i64 {
    v.div_euclid(2)
}

/// Port of `_rank_proxies_from_json` (`sms_tool/proxy/health.py`).
pub fn rank_proxies(
    health_json: String,
    proxies: Vec<String>,
    now: f64,
) -> Result<Vec<String>, String> {
    if proxies.is_empty() {
        return Ok(Vec::new());
    }
    let parsed_map: Map<String, Value> = match serde_json::from_str::<Value>(&health_json) {
        Ok(Value::Object(map)) => map,
        _ => Map::new(),
    };

    // Build lookup of non-empty row objects so empty `{}` stays falsy like Python's `or`.
    let rows: HashMap<&str, &Map<String, Value>> = parsed_map
        .iter()
        .filter_map(|(k, v)| match v {
            Value::Object(obj) if !obj.is_empty() => Some((k.as_str(), obj)),
            _ => None,
        })
        .collect();

    let mut seen: HashSet<String> = HashSet::with_capacity(proxies.len());
    let mut scored: Vec<(u8, f64, i64, String)> = Vec::with_capacity(proxies.len());

    for proxy in proxies {
        if !seen.insert(proxy.clone()) {
            continue;
        }
        let row = if rows.is_empty() {
            None
        } else {
            let tkey = template_key_str(&proxy)?;
            rows.get(tkey.as_str())
                .copied()
                .or_else(|| {
                    let k = key_str(&proxy);
                    rows.get(k.as_str()).copied()
                })
                .or_else(|| {
                    let ek = endpoint_key_str(&proxy);
                    rows.get(ek.as_str()).copied()
                })
        };

        let (bucket, metric, failure) = match row {
            Some(r) => {
                let cooldown = json_f64(r, "cooldown_until");
                if cooldown > now {
                    (1u8, cooldown, 0i64)
                } else {
                    let mut success = json_i64(r, "success");
                    let mut failure = json_i64(r, "failure");
                    let last_ts = json_f64(r, "updated_at");
                    if last_ts > 0.0 && (now - last_ts) >= DECAY_WINDOW_SECONDS {
                        success = py_floordiv_2(success);
                        failure = py_floordiv_2(failure);
                    }
                    let rate = (success as f64 + SMOOTHING_PRIOR)
                        / (success as f64 + failure as f64 + 2.0 * SMOOTHING_PRIOR);
                    (0u8, -rate, failure)
                }
            }
            None => {
                if 0.0 > now {
                    (1u8, 0.0, 0i64)
                } else {
                    (0u8, -0.5, 0i64)
                }
            }
        };
        scored.push((bucket, metric, failure, proxy));
    }

    // Rust's `sort_by` is stable (drift sort), matching Python's Timsort on ties.
    scored.sort_by(|a, b| {
        a.0.cmp(&b.0)
            .then_with(|| a.1.total_cmp(&b.1))
            .then_with(|| a.2.cmp(&b.2))
    });

    Ok(scored.into_iter().map(|(_, _, _, p)| p).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ranks_proven_above_fresh_above_failed_above_cooling() {
        let p_good = "http://user-region-us-sid-1111:pw@good.example:8080".to_string();
        let p_fresh = "http://user-region-us-sid-2222:pw@fresh.example:8080".to_string();
        let p_bad = "http://user-region-us-sid-3333:pw@bad.example:8080".to_string();
        let p_cool = "http://user-region-us-sid-4444:pw@cool.example:8080".to_string();

        let k_good = proxy_health_template_key(p_good.clone()).expect("tkey");
        let k_bad = proxy_health_template_key(p_bad.clone()).expect("tkey");
        let k_cool = proxy_health_template_key(p_cool.clone()).expect("tkey");
        let now = 1_700_000_000.0;
        let json_text = serde_json::json!({
            k_good: {"success": 8, "failure": 1, "cooldown_until": 0, "updated_at": now - 60.0},
            k_bad: {"success": 0, "failure": 2, "cooldown_until": 0, "updated_at": now - 60.0},
            k_cool: {"success": 0, "failure": 5, "cooldown_until": now + 120.0, "updated_at": now - 10.0},
        })
        .to_string();

        let ranked = rank_proxies(
            json_text,
            vec![
                p_cool.clone(),
                p_bad.clone(),
                p_fresh.clone(),
                p_good.clone(),
                p_fresh.clone(),
            ],
            now,
        )
        .expect("rank");
        assert_eq!(ranked, vec![p_good, p_fresh, p_bad, p_cool]);
    }
}
