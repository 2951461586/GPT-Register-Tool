//! Rust port of `_playwright_proxy` from
//! `sms_tool/registration_drivers/browser_session.py`.

#![forbid(unsafe_code)]

use sms_py_common::proxy::playwright_proxy_normalized;

pub fn _playwright_proxy(proxy: serde_json::Value) -> Result<Option<serde_json::Value>, String> {
    playwright_proxy_normalized(&proxy)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn converts_socks5h_and_credentials_to_playwright_dict() {
        assert_eq!(_playwright_proxy(json!(null)).unwrap(), None);
        assert_eq!(_playwright_proxy(json!("   ")).unwrap(), None);
        assert_eq!(
            _playwright_proxy(json!("socks5h://u%401:p%3A2@127.0.0.1:10808")).unwrap(),
            Some(json!({
                "server": "socks5://127.0.0.1:10808",
                "username": "u@1",
                "password": "p:2",
            }))
        );
        assert_eq!(
            _playwright_proxy(json!("proxy.example:8080:user1:pass1")).unwrap(),
            Some(json!({
                "server": "http://proxy.example:8080",
                "username": "user1",
                "password": "pass1",
            }))
        );
    }
}
