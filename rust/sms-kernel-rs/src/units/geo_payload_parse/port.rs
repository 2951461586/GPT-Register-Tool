//! Rust port of Cloudflare trace and JSON exit-geo parsers from
//! `sms_tool/geo/resolver.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::{Map, Value};

fn asn_in_org_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)^\s*(AS\d+)\b").expect("valid asn org regex"))
}

fn asn_bare_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"^\s*(\d+)\s*$").expect("valid asn bare regex"))
}

fn loc_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^loc=([A-Za-z]{2})\s*$").expect("valid loc regex"))
}

fn trace_ip_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?m)^ip=([^\s]+)\s*$").expect("valid trace ip regex"))
}

fn py_truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn py_str_or_empty(v: Option<&Value>) -> String {
    if !py_truthy(v) {
        return String::new();
    }
    match v.expect("truthy value") {
        Value::Bool(true) => "True".to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

fn py_or<'a>(candidates: &[Option<&'a Value>]) -> Option<&'a Value> {
    for item in candidates {
        if py_truthy(*item) {
            return *item;
        }
    }
    None
}

pub fn extract_asn_map(data: &Map<String, Value>) -> String {
    let mut candidates: Vec<Option<&Value>> = Vec::with_capacity(5);
    if let Some(conn) = data.get("connection").and_then(Value::as_object) {
        candidates.push(conn.get("asn"));
        candidates.push(conn.get("as"));
    }
    candidates.push(data.get("asn"));
    candidates.push(data.get("as"));
    candidates.push(data.get("org"));
    for cand in candidates {
        let raw = py_str_or_empty(cand);
        let text = raw.trim();
        if text.is_empty() {
            continue;
        }
        if let Some(cap) = asn_in_org_re().captures(text)
            && let Some(m) = cap.get(1)
        {
            return m.as_str().to_uppercase();
        }
        if let Some(cap) = asn_bare_re().captures(text)
            && let Some(m) = cap.get(1)
        {
            return format!("AS{}", m.as_str());
        }
    }
    String::new()
}

pub fn extract_asn(data: Value) -> Result<String, String> {
    let Value::Object(map) = data else {
        let ty = match &data {
            Value::Null => "NoneType",
            Value::Bool(_) => "bool",
            Value::String(_) => "str",
            Value::Array(_) => "list",
            Value::Number(n) if n.is_f64() && n.as_i64().is_none() && n.as_u64().is_none() => "float",
            Value::Number(_) => "int",
            Value::Object(_) => unreachable!(),
        };
        return Err(format!("AttributeError: '{ty}' object has no attribute 'get'"));
    };
    Ok(extract_asn_map(&map))
}

pub fn parse_trace_fields(text: Option<String>) -> Result<Option<(String, String)>, String> {
    let body = text.unwrap_or_default();
    let Some(loc_cap) = loc_re().captures(&body) else {
        return Ok(None);
    };
    let Some(loc_m) = loc_cap.get(1) else {
        return Ok(None);
    };
    let country = loc_m.as_str().trim().to_uppercase();
    let ip = trace_ip_re()
        .captures(&body)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_string())
        .unwrap_or_default();
    Ok(Some((ip, country)))
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NormalizedGeoFields {
    pub ip: String,
    pub country: String,
    pub rejected_country: String,
    pub region: String,
    pub city: String,
    pub timezone: String,
    pub org: String,
    pub asn: String,
    pub isp: String,
    pub reverse_dns: String,
    pub is_proxy: bool,
    pub is_vpn: bool,
    pub is_hosting: bool,
}

pub fn normalize_geo_fields(data: Value) -> Result<Option<NormalizedGeoFields>, String> {
    let Value::Object(map) = data else {
        return Ok(None);
    };
    let tz_val = match map.get("timezone") {
        Some(Value::Object(tz_map)) => py_or(&[tz_map.get("id"), tz_map.get("name")]),
        other => other,
    };
    let timezone = py_str_or_empty(tz_val).trim().to_string();

    let mut country = String::new();
    let mut rejected_country = String::new();
    for field_name in ["country_code", "countryCode", "country"] {
        let raw = py_str_or_empty(map.get(field_name));
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            continue;
        }
        if trimmed.chars().count() == 2 && trimmed.chars().all(char::is_alphabetic) {
            country = trimmed.to_uppercase();
            rejected_country.clear();
            break;
        }
        if rejected_country.is_empty() {
            rejected_country = trimmed.to_string();
        }
    }

    let conn = map.get("connection").and_then(Value::as_object);
    let org_val = py_or(&[map.get("org"), map.get("isp")])
        .or_else(|| conn.and_then(|c| py_or(&[c.get("org")])));
    let isp_val = py_or(&[map.get("isp")]).or_else(|| conn.and_then(|c| py_or(&[c.get("isp")])));

    let mut blocks: Vec<&Map<String, Value>> = Vec::with_capacity(3);
    if let Some(p) = map.get("privacy").and_then(Value::as_object) {
        blocks.push(p);
    }
    if let Some(s) = map.get("security").and_then(Value::as_object) {
        blocks.push(s);
    }
    blocks.push(&map);
    let flag = |name: &str| {
        blocks
            .iter()
            .any(|b| matches!(b.get(name), Some(Value::Bool(true))))
    };

    Ok(Some(NormalizedGeoFields {
        ip: py_str_or_empty(py_or(&[map.get("ip"), map.get("query")])),
        country,
        rejected_country,
        region: py_str_or_empty(py_or(&[map.get("region"), map.get("regionName")])),
        city: py_str_or_empty(map.get("city")),
        timezone,
        org: py_str_or_empty(org_val),
        asn: extract_asn_map(&map),
        isp: py_str_or_empty(isp_val),
        reverse_dns: py_str_or_empty(map.get("hostname")).trim().to_lowercase(),
        is_proxy: flag("proxy"),
        is_vpn: flag("vpn"),
        is_hosting: flag("hosting"),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn trace_and_geo_json_match_python() {
        assert_eq!(
            parse_trace_fields(Some("fl=1\nip=198.51.100.9\nloc=us\nts=1\n".into())).unwrap(),
            Some(("198.51.100.9".to_string(), "US".to_string()))
        );
        let ipwho = json!({
            "ip": "203.0.113.5",
            "country": "Philippines",
            "country_code": "ph",
            "region": "Metro Manila",
            "city": "Manila",
            "timezone": {"id": "Asia/Manila"},
            "connection": {"asn": 9299, "isp": "PLDT", "org": "Philippine Long Distance"},
            "security": {"proxy": false, "vpn": true}
        });
        let fields = normalize_geo_fields(ipwho).unwrap().unwrap();
        assert_eq!(fields.country, "PH");
        assert_eq!(fields.rejected_country, "");
        assert_eq!(fields.timezone, "Asia/Manila");
        assert_eq!(fields.asn, "AS9299");
        assert!(fields.is_vpn);
        assert!(!fields.is_proxy);
    }
}
