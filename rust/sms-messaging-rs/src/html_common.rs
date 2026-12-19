//! Shared Python-compatible HTML entity unescaping for `sms-messaging-rs`.
//!
//! Consolidated from duplicate copies in `gmail_html`, `cfworker_html`, and `icloud_html`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;

fn charref_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"&(#[0-9]+;?|#[xX][0-9a-fA-F]+;?|[^\t\n\f <&#;]{1,32};?)").expect("valid regex")
    })
}

fn invalid_charref(num: u32) -> Option<&'static str> {
    match num {
        0x00 => Some("\u{fffd}"),
        0x0d => Some("\r"),
        0x80 => Some("\u{20ac}"),
        0x81 => Some("\u{0081}"),
        0x82 => Some("\u{201a}"),
        0x83 => Some("\u{0192}"),
        0x84 => Some("\u{201e}"),
        0x85 => Some("\u{2026}"),
        0x86 => Some("\u{2020}"),
        0x87 => Some("\u{2021}"),
        0x88 => Some("\u{02c6}"),
        0x89 => Some("\u{2030}"),
        0x8a => Some("\u{0160}"),
        0x8b => Some("\u{2039}"),
        0x8c => Some("\u{0152}"),
        0x8d => Some("\u{008d}"),
        0x8e => Some("\u{017d}"),
        0x8f => Some("\u{008f}"),
        0x90 => Some("\u{0090}"),
        0x91 => Some("\u{2018}"),
        0x92 => Some("\u{2019}"),
        0x93 => Some("\u{201c}"),
        0x94 => Some("\u{201d}"),
        0x95 => Some("\u{2022}"),
        0x96 => Some("\u{2013}"),
        0x97 => Some("\u{2014}"),
        0x98 => Some("\u{02dc}"),
        0x99 => Some("\u{2122}"),
        0x9a => Some("\u{0161}"),
        0x9b => Some("\u{203a}"),
        0x9c => Some("\u{0153}"),
        0x9d => Some("\u{009d}"),
        0x9e => Some("\u{017e}"),
        0x9f => Some("\u{0178}"),
        _ => None,
    }
}

fn is_invalid_codepoint(num: u32) -> bool {
    matches!(
        num,
        0x01..=0x08 | 0x0b | 0x0e..=0x1f | 0x7f..=0x9f | 0xfdd0..=0xfdef
    ) || ((num & 0xffff) == 0xfffe || (num & 0xffff) == 0xffff)
}

/// Exact equivalent of Python's `html.unescape(s)`.
pub fn html_unescape(s: &str) -> String {
    if !s.contains('&') {
        return s.to_string();
    }
    let mut out = String::with_capacity(s.len());
    let mut last = 0usize;
    for caps in charref_re().captures_iter(s) {
        let Some(m) = caps.get(0) else {
            continue;
        };
        let Some(inner_m) = caps.get(1) else {
            continue;
        };
        out.push_str(&s[last..m.start()]);
        last = m.end();
        let inner = inner_m.as_str();
        if let Some(rest) = inner.strip_prefix('#') {
            let parsed =
                if let Some(hex) = rest.strip_prefix('x').or_else(|| rest.strip_prefix('X')) {
                    u32::from_str_radix(hex.trim_end_matches(';'), 16).ok()
                } else {
                    rest.trim_end_matches(';').parse::<u32>().ok()
                };
            match parsed {
                Some(num) => {
                    if let Some(rep) = invalid_charref(num) {
                        out.push_str(rep);
                    } else if (0xd800..=0xdfff).contains(&num) || num > 0x10ffff {
                        out.push('\u{fffd}');
                    } else if !is_invalid_codepoint(num)
                        && let Some(ch) = char::from_u32(num)
                    {
                        out.push(ch);
                    }
                }
                None => {
                    out.push('\u{fffd}');
                }
            }
        } else {
            let mut probe = String::with_capacity(inner.len() + 1);
            probe.push('&');
            probe.push_str(inner);
            let decoded = html_escape::decode_html_entities(&probe);
            if decoded != probe {
                out.push_str(&decoded);
            } else {
                let mut resolved = format!("&{inner}");
                for x in (2..inner.len()).rev() {
                    if !inner.is_char_boundary(x) {
                        continue;
                    }
                    let candidate = format!("&{};", &inner[..x]);
                    let decoded = html_escape::decode_html_entities(&candidate);
                    if decoded != candidate {
                        resolved = format!("{decoded}{}", &inner[x..]);
                        break;
                    }
                }
                out.push_str(&resolved);
            }
        }
    }
    out.push_str(&s[last..]);
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn unescapes_named_and_numeric_entities() {
        assert_eq!(
            html_unescape("a &amp; b &#x27;c&#39; &#x80;"),
            "a & b 'c' €"
        );
        assert_eq!(html_unescape("plain text"), "plain text");
    }
}
