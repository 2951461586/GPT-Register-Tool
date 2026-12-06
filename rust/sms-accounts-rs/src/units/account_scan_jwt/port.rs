//! Rust port of JWT plan-type extraction in `sms_tool/accounts/account_scan.py`.

use serde_json::Value;
use sms_py_common::jwt::py_urlsafe_b64decode_ascii;

fn is_py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i != 0
            } else if let Some(u) = n.as_u64() {
                u != 0
            } else if let Some(f) = n.as_f64() {
                f != 0.0
            } else {
                true
            }
        }
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

pub fn _jwt_plan_type(token: String) -> Result<serde_json::Value, String> {
    let raw = token.as_str();
    let mut parts = raw.split('.');
    let _header = parts.next();
    let Some(segment) = parts.next() else {
        return Ok(Value::String(String::new()));
    };
    if segment.is_empty() {
        return Ok(Value::String(String::new()));
    }
    let Some(decoded) = py_urlsafe_b64decode_ascii(segment) else {
        return Ok(Value::String(String::new()));
    };
    let Ok(body) = serde_json::from_slice::<Value>(&decoded) else {
        return Ok(Value::String(String::new()));
    };
    let Some(auth) = body
        .as_object()
        .and_then(|m| m.get("https://api.openai.com/auth"))
        .and_then(|v| v.as_object())
    else {
        return Ok(Value::String(String::new()));
    };
    if let Some(v) = auth.get("chatgpt_plan_type")
        && is_py_truthy(v)
    {
        return Ok(v.clone());
    }
    if let Some(v) = auth.get("plan_type")
        && is_py_truthy(v)
    {
        return Ok(v.clone());
    }
    Ok(Value::String(String::new()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn extracts_chatgpt_plan_type_or_fallback() {
        // {"https://api.openai.com/auth":{"chatgpt_plan_type":"plus"}}
        let tok =
            "a.eyJodHRwczovL2FwaS5vcGVuYWkuY29tL2F1dGgiOnsiY2hhdGdwdF9wbGFuX3R5cGUiOiJwbHVzIn19.c";
        assert_eq!(_jwt_plan_type(tok.to_string()).unwrap(), json!("plus"));
        assert_eq!(_jwt_plan_type(String::new()).unwrap(), json!(""));
        assert_eq!(_jwt_plan_type("bad".to_string()).unwrap(), json!(""));
    }
}
