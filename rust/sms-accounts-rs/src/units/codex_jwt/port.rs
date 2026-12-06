//! Rust port of JWT payload decoding in `sms_tool/codex/export.py`.

use serde_json::{Map, Value};
use sms_py_common::jwt::py_urlsafe_b64decode_ascii;

pub fn _jwt_claims(token: String) -> Result<serde_json::Value, String> {
    let mut parts = token.split('.');
    let _header = parts.next();
    let Some(segment) = parts.next() else {
        return Ok(Value::Object(Map::new()));
    };
    let Some(decoded) = py_urlsafe_b64decode_ascii(segment) else {
        return Ok(Value::Object(Map::new()));
    };
    let Ok(text) = std::str::from_utf8(&decoded) else {
        return Ok(Value::Object(Map::new()));
    };
    match serde_json::from_str::<Value>(text) {
        Ok(val) => Ok(val),
        Err(_) => Ok(Value::Object(Map::new())),
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn decodes_valid_jwt_claims_and_handles_invalid() {
        let tok = "eyJhbGciOiJub25lIn0.eyJzdWIiOiJ1MSIsImV4cCI6MTkwMDAwMDAwMH0.sig";
        assert_eq!(
            _jwt_claims(tok.to_string()).unwrap(),
            json!({"sub": "u1", "exp": 1900000000})
        );
        assert_eq!(_jwt_claims("invalid".to_string()).unwrap(), json!({}));
    }
}
