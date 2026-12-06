//! Rust port of `_playwright_proxy` from
//! `sms_tool/payment/capability_browser.py`.

#![forbid(unsafe_code)]

use sms_py_common::proxy::playwright_proxy_urlsplit_strict;

pub fn _playwright_proxy(proxy: serde_json::Value) -> Result<Option<serde_json::Value>, String> {
    playwright_proxy_urlsplit_strict(&proxy)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn converts_proxy_and_errors_on_bad_port() {
        assert_eq!(_playwright_proxy(json!(null)).unwrap(), None);
        assert_eq!(_playwright_proxy(json!("http://[bad:8080")).unwrap(), None);
        assert_eq!(
            _playwright_proxy(json!("socks5h://u%401:p%3A2@127.0.0.1:1080")).unwrap(),
            Some(json!({
                "server": "socks5://127.0.0.1:1080",
                "username": "u@1",
                "password": "p:2",
            }))
        );
        assert!(_playwright_proxy(json!("http://host:99999")).is_err());
    }
}
