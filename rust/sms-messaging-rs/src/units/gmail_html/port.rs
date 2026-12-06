//! Rust port of HTML-to-text stripping from `sms_tool/providers/mailbox_gmail.py`.

use memchr::memchr;
use serde_json::Value;
use sms_py_common::pytext::{
    percent_decode as percent_unquote, py_is_space, py_repr_into, py_str_or_empty,
};

use crate::html_common::html_unescape;

/// Find the earliest ASCII case-insensitive occurrence of `needle` (lowercase ASCII)
/// inside `haystack[from..]`, returning the absolute byte index in `haystack`.
#[inline]
fn find_ascii_ci(haystack: &[u8], from: usize, needle: &[u8]) -> Option<usize> {
    let first = needle[0];
    let mut pos = from;
    while pos + needle.len() <= haystack.len() {
        let rel = memchr(first, &haystack[pos..])?;
        let start = pos + rel;
        if start + needle.len() > haystack.len() {
            return None;
        }
        if haystack[start..start + needle.len()].eq_ignore_ascii_case(needle) {
            return Some(start);
        }
        pos = start + 1;
    }
    None
}

/// Exact equivalent of `re.sub(r"(?is)<(script|style).*?</\1>", " ", text)`.
fn strip_script_style_blocks(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = String::with_capacity(text.len());
    let mut pos = 0usize;
    let mut copied_until = 0usize;
    while pos < bytes.len() {
        let Some(rel) = memchr(b'<', &bytes[pos..]) else {
            break;
        };
        let lt = pos + rel;
        let after_lt = lt + 1;
        let closing: Option<(&[u8], usize)> = if after_lt + 6 <= bytes.len()
            && bytes[after_lt..after_lt + 6].eq_ignore_ascii_case(b"script")
        {
            Some((b"</script>", after_lt + 6))
        } else if after_lt + 5 <= bytes.len()
            && bytes[after_lt..after_lt + 5].eq_ignore_ascii_case(b"style")
        {
            Some((b"</style>", after_lt + 5))
        } else {
            None
        };
        if let Some((close_tag, search_from)) = closing
            && let Some(close_idx) = find_ascii_ci(bytes, search_from, close_tag)
        {
            out.push_str(&text[copied_until..lt]);
            out.push(' ');
            let end = close_idx + close_tag.len();
            copied_until = end;
            pos = end;
            continue;
        }
        pos = lt + 1;
    }
    out.push_str(&text[copied_until..]);
    out
}

/// Exact equivalent of `re.sub(r"(?s)<[^>]+>", " ", text)`.
fn strip_html_tags(text: &str) -> String {
    let bytes = text.as_bytes();
    if memchr(b'<', bytes).is_none() {
        return text.to_string();
    }
    let mut out = String::with_capacity(text.len());
    let mut pos = 0usize;
    let mut copied_until = 0usize;
    while pos < bytes.len() {
        let Some(rel) = memchr(b'<', &bytes[pos..]) else {
            break;
        };
        let lt = pos + rel;
        let Some(gt_rel) = memchr(b'>', &bytes[lt + 1..]) else {
            break;
        };
        if gt_rel == 0 {
            // `<>` does not match `<[^>]+>`.
            pos = lt + 2;
            continue;
        }
        let gt = lt + 1 + gt_rel;
        out.push_str(&text[copied_until..lt]);
        out.push(' ');
        copied_until = gt + 1;
        pos = gt + 1;
    }
    out.push_str(&text[copied_until..]);
    out
}

/// Exact equivalent of `re.sub(r"\s+", " ", text).strip()`.
fn collapse_whitespace_and_strip(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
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

pub fn _html_to_text(value: serde_json::Value) -> Result<String, String> {
    let raw = py_str_or_empty(&value);
    if raw.is_empty() {
        return Ok(String::new());
    }
    let no_blocks = strip_script_style_blocks(&raw);
    let no_tags = strip_html_tags(&no_blocks);
    let unescaped = html_unescape(&no_tags);
    Ok(collapse_whitespace_and_strip(&unescaped))
}

pub fn _parse_proxy_url(proxy: serde_json::Value) -> Result<serde_json::Value, String> {
    let raw = py_str_or_empty(&proxy);
    let trimmed = raw.trim_matches(py_is_space);
    if trimmed.is_empty() {
        return Err("RuntimeError: empty gmail imap proxy".to_string());
    }
    let prefixed = if trimmed.contains("://") {
        trimmed.to_string()
    } else {
        format!("http://{trimmed}")
    };

    let cleaned: String = prefixed
        .trim_start_matches(|c: char| (c as u32) <= 0x20)
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let s = cleaned.as_str();

    let (scheme_raw, rest) = if let Some(idx) = s.find(':') {
        let cand = &s[..idx];
        let valid_scheme = !cand.is_empty()
            && cand.as_bytes()[0].is_ascii_alphabetic()
            && cand
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'));
        if valid_scheme {
            (cand.to_ascii_lowercase(), &s[idx + 1..])
        } else {
            (String::new(), s)
        }
    } else {
        (String::new(), s)
    };
    let scheme = if scheme_raw.is_empty() {
        "http".to_string()
    } else {
        scheme_raw
    };

    let before_frag = rest.split_once('#').map_or(rest, |(a, _)| a);
    let before_query = before_frag.split_once('?').map_or(before_frag, |(a, _)| a);
    let netloc = if let Some(after) = before_query.strip_prefix("//") {
        match after.find('/') {
            Some(pos) => &after[..pos],
            None => after,
        }
    } else {
        ""
    };

    let (userinfo, hostinfo) = match netloc.rfind('@') {
        Some(pos) => (Some(&netloc[..pos]), &netloc[pos + 1..]),
        None => (None, netloc),
    };

    if (hostinfo.contains('[') && !hostinfo.contains(']'))
        || (hostinfo.contains(']') && !hostinfo.contains('['))
    {
        return Err("ValueError: Invalid IPv6 URL".to_string());
    }

    let (host, port_str) = if let Some(after_open) = hostinfo.strip_prefix('[') {
        let Some(close) = after_open.find(']') else {
            return Err("ValueError: Invalid IPv6 URL".to_string());
        };
        let h = &after_open[..close];
        let ip_part = h.split('%').next().unwrap_or(h);
        if ip_part.parse::<std::net::Ipv6Addr>().is_err() {
            return Err(format!(
                "ValueError: {h:?} does not appear to be an IPv4 or IPv6 address"
            ));
        }
        let tail = &after_open[close + 1..];
        let p = tail.strip_prefix(':').unwrap_or("");
        (h.to_lowercase(), p)
    } else if hostinfo.contains('[') || hostinfo.contains(']') {
        return Err("ValueError: Invalid IPv6 URL".to_string());
    } else if let Some((h, p)) = hostinfo.split_once(':') {
        (h.to_lowercase(), p)
    } else {
        (hostinfo.to_lowercase(), "")
    };

    if host.is_empty() {
        let mut repr = String::new();
        py_repr_into(&proxy, &mut repr);
        return Err(format!("RuntimeError: invalid gmail imap proxy: {repr}"));
    }

    let parsed_port: Option<u16> = if port_str.is_empty() {
        None
    } else if port_str.bytes().all(|b| b.is_ascii_digit()) {
        match port_str.parse::<u32>() {
            Ok(v) if v <= 65535 => Some(v as u16),
            _ => {
                return Err(format!(
                    "ValueError: Port out of range 0-65535: {port_str:?}"
                ));
            }
        }
    } else {
        return Err(format!(
            "ValueError: Port could not be cast to integer value as {port_str:?}"
        ));
    };

    let port: i64 = match parsed_port {
        Some(p) if p > 0 => i64::from(p),
        _ => match scheme.as_str() {
            "socks5" | "socks5h" => 1080,
            "http" | "https" => 8080,
            _ => 0,
        },
    };

    let (username, password) = match userinfo {
        Some(u) => match u.split_once(':') {
            Some((user, pass)) => (percent_unquote(user), percent_unquote(pass)),
            None => (percent_unquote(u), String::new()),
        },
        None => (String::new(), String::new()),
    };

    let mut obj = serde_json::Map::with_capacity(5);
    obj.insert("scheme".to_string(), Value::String(scheme));
    obj.insert("host".to_string(), Value::String(host));
    obj.insert("port".to_string(), Value::Number(port.into()));
    obj.insert("username".to_string(), Value::String(username));
    obj.insert("password".to_string(), Value::String(password));
    Ok(Value::Object(obj))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn html_to_text_strips_blocks_tags_and_entities() {
        let html = "<html><head><STYLE>.x{color:red}</STYLE><script>var a=1;</script></head><body><p>Code: <b>482910</b> &amp; &nbsp; valid</p></body></html>";
        assert_eq!(_html_to_text(json!(html)).unwrap(), "Code: 482910 & valid");
    }

    #[test]
    fn html_to_text_preserves_empty_angle_brackets() {
        assert_eq!(_html_to_text(json!("a <> b <<c> d")).unwrap(), "a <> b d");
    }
}
