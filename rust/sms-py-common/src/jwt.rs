//! Shared Python-exact base64url and JWT segment/payload decoding helpers.

#![forbid(unsafe_code)]

use serde_json::{Map, Value};

#[inline]
pub fn b64url_val(b: u8) -> Option<u8> {
    match b {
        b'A'..=b'Z' => Some(b - b'A'),
        b'a'..=b'z' => Some(b - b'a' + 26),
        b'0'..=b'9' => Some(b - b'0' + 52),
        b'+' | b'-' => Some(62),
        b'/' | b'_' => Some(63),
        _ => None,
    }
}

/// Exact equivalent of Python's `base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))`
/// on ASCII strings (ignores non-alphabet characters, stops at first valid `=` pad boundary).
pub fn py_urlsafe_b64decode_ascii(segment: &str) -> Option<Vec<u8>> {
    if !segment.is_ascii() {
        return None;
    }
    let pad_len = (4 - (segment.len() % 4)) % 4;
    let mut buf: Vec<u8> = Vec::with_capacity(segment.len() + pad_len);
    buf.extend_from_slice(segment.as_bytes());
    buf.resize(segment.len() + pad_len, b'=');

    let mut out = Vec::with_capacity(buf.len() * 3 / 4);
    let mut quad = [0u8; 4];
    let mut qlen = 0usize;
    let mut eq_seen = 0usize;

    for &b in &buf {
        if b == b'=' {
            if qlen >= 2 {
                eq_seen += 1;
                if qlen + eq_seen >= 4 {
                    break;
                }
            }
            continue;
        }
        if eq_seen > 0 {
            continue;
        }
        if let Some(v) = b64url_val(b) {
            quad[qlen] = v;
            qlen += 1;
            if qlen == 4 {
                out.push((quad[0] << 2) | (quad[1] >> 4));
                out.push((quad[1] << 4) | (quad[2] >> 2));
                out.push((quad[2] << 6) | quad[3]);
                qlen = 0;
            }
        }
    }

    match (qlen, eq_seen) {
        (0, _) => Some(out),
        (2, e) if e >= 2 => {
            out.push((quad[0] << 2) | (quad[1] >> 4));
            Some(out)
        }
        (3, e) if e >= 1 => {
            out.push((quad[0] << 2) | (quad[1] >> 4));
            out.push((quad[1] << 4) | (quad[2] >> 2));
            Some(out)
        }
        _ => None,
    }
}

/// Decode a single base64url-encoded JSON segment as a `serde_json::Value`.
pub fn decode_jwt_segment_value(segment: &str) -> Option<Value> {
    let raw = py_urlsafe_b64decode_ascii(segment)?;
    let text = std::str::from_utf8(&raw).ok()?;
    serde_json::from_str::<Value>(text).ok()
}

/// Decode `_jwt_claims` contract: returns a JSON Value (empty object on failure).
pub fn jwt_claims_value(token: &str) -> Value {
    let mut parts = token.split('.');
    let _header = parts.next();
    let Some(segment) = parts.next() else {
        return Value::Object(Map::new());
    };
    let Some(decoded) = py_urlsafe_b64decode_ascii(segment) else {
        return Value::Object(Map::new());
    };
    let Ok(text) = std::str::from_utf8(&decoded) else {
        return Value::Object(Map::new());
    };
    serde_json::from_str::<Value>(text).unwrap_or_else(|_| Value::Object(Map::new()))
}

/// Decode the second `.`-delimited segment of a JWT into a JSON object map.
pub fn decode_jwt_payload_map(token: &str) -> Option<Map<String, Value>> {
    let mut parts = token.split('.');
    let _header = parts.next()?;
    let payload = parts.next()?;
    match decode_jwt_segment_value(payload)? {
        Value::Object(map) => Some(map),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decodes_jwt_payload_and_rejects_bad_input() {
        let tok = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ1MSIsImV4cCI6MTcwMDAwMDAwMH0.sig";
        let map = decode_jwt_payload_map(tok).expect("valid jwt");
        assert_eq!(map.get("sub").and_then(Value::as_str), Some("u1"));
        assert_eq!(map.get("exp").and_then(Value::as_i64), Some(1_700_000_000));
        assert!(decode_jwt_payload_map("not-a-jwt").is_none());
        assert!(py_urlsafe_b64decode_ascii("héllo").is_none());
    }
}
