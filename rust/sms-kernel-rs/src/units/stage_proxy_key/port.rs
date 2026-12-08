//! Rust port of `proxy_key` from `sms_tool/proxy/stage_health.py`.

#![forbid(unsafe_code)]

use sms_py_common::proxy::stage_proxy_key_hex;

pub fn proxy_key(proxy: Option<String>) -> Result<String, String> {
    let raw = proxy.unwrap_or_default();
    stage_proxy_key_hex(&raw)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_proxy_returns_direct_and_sticky_sessions_collapse() {
        assert_eq!(proxy_key(None).unwrap(), "direct");
        assert_eq!(proxy_key(Some("   ".into())).unwrap(), "direct");
        let k1 = proxy_key(Some(
            "http://user-region-us-sid-abc123:pass@gate.example.com:8000".into(),
        ))
        .unwrap();
        let k2 = proxy_key(Some(
            "http://user-region-us-sid-xyz789:pass@gate.example.com:8000".into(),
        ))
        .unwrap();
        assert_eq!(k1.len(), 24);
        assert_eq!(k1, k2);
    }
}
