//! Rust port of `extract_web_deployment_attestation` and `_compact_diagnostic`
//! from `sms_tool/payment/wire.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use sms_py_common::pytext::{py_is_space, py_str_or_empty, py_trim};

#[derive(Clone, Copy, Debug)]
pub enum LimitNum {
    Int(i64),
    Float(f64),
}

struct AttestationRegexes {
    json_re: Regex,
    alt_re: Regex,
}

fn rx() -> &'static AttestationRegexes {
    static CACHE: OnceLock<AttestationRegexes> = OnceLock::new();
    CACHE.get_or_init(|| AttestationRegexes {
        json_re: Regex::new(
            r#"\\?"webDeploymentAttestation\\?"[\s\x1c-\x1f]*:[\s\x1c-\x1f]*\\?"([^"\\]+)\\?""#,
        )
        .expect("valid regex"),
        alt_re: Regex::new(
            r#"[^A-Za-z0-9]webDeploymentAttestation[=:][\s\x1c-\x1f]*["']?([A-Za-z0-9._-]+)"#,
        )
        .expect("valid regex"),
    })
}

pub fn extract_web_deployment_attestation(html: serde_json::Value) -> Result<String, String> {
    let text = py_str_or_empty(&html);
    if !text.contains("webDeploymentAttestation") {
        return Ok(String::new());
    }
    let regs = rx();
    for pattern in [&regs.json_re, &regs.alt_re] {
        if let Some(caps) = pattern.captures(&text)
            && let Some(m) = caps.get(1)
        {
            let value = py_trim(m.as_str());
            if !value.is_empty() && value.contains('.') {
                return Ok(value.to_string());
            }
        }
    }
    Ok(String::new())
}

fn collapse_whitespace_and_strip(text: &str) -> String {
    let mut out = String::with_capacity(text.len().min(256));
    let mut in_space = false;
    let mut has_output = false;
    for ch in text.chars() {
        if py_is_space(ch) {
            if has_output {
                in_space = true;
            }
        } else {
            if in_space {
                out.push(' ');
                in_space = false;
            }
            out.push(ch);
            has_output = true;
        }
    }
    out
}

pub fn _compact_diagnostic(
    value: serde_json::Value,
    limit: Option<LimitNum>,
) -> Result<String, String> {
    let raw = py_str_or_empty(&value);
    let collapsed = collapse_whitespace_and_strip(&raw);
    let char_count = collapsed.chars().count();
    match limit.unwrap_or(LimitNum::Int(180)) {
        LimitNum::Int(lim) => {
            if (char_count as i64) <= lim {
                return Ok(collapsed);
            }
            let end_idx = lim.saturating_sub(3);
            let take_chars = if end_idx < 0 {
                ((char_count as i64).saturating_add(end_idx)).max(0) as usize
            } else {
                end_idx as usize
            };
            let mut out: String = collapsed.chars().take(take_chars).collect();
            out.push_str("...");
            Ok(out)
        }
        LimitNum::Float(lim) => {
            if (char_count as f64) <= lim {
                Ok(collapsed)
            } else {
                Err(
                    "TypeError: slice indices must be integers or None or have an __index__ method"
                        .to_string(),
                )
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn extracts_attestation_tokens() {
        let html = r#"<script>{"webDeploymentAttestation":"hdr.payload.sig"}</script>"#;
        assert_eq!(
            extract_web_deployment_attestation(json!(html)).unwrap(),
            "hdr.payload.sig"
        );
        let alt = "foo?webDeploymentAttestation=abc.def&bar=1";
        assert_eq!(
            extract_web_deployment_attestation(json!(alt)).unwrap(),
            "abc.def"
        );
        assert_eq!(
            extract_web_deployment_attestation(json!("webDeploymentAttestation=no.prefix"))
                .unwrap(),
            ""
        );
    }

    #[test]
    fn compacts_and_truncates_diagnostics() {
        assert_eq!(
            _compact_diagnostic(json!("  a\r\n\tb   c  "), Some(LimitNum::Int(180))).unwrap(),
            "a b c"
        );
        assert_eq!(
            _compact_diagnostic(json!("abcdef"), Some(LimitNum::Int(5))).unwrap(),
            "ab..."
        );
        assert!(_compact_diagnostic(json!("abcdef"), Some(LimitNum::Float(2.5))).is_err());
    }
}
