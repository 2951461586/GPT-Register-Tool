//! Rust port of JWT payload decoding in `sms_tool/codex/export.py`.

use sms_py_common::jwt::jwt_claims_value;

pub fn _jwt_claims(token: String) -> Result<serde_json::Value, String> {
    Ok(jwt_claims_value(&token))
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
