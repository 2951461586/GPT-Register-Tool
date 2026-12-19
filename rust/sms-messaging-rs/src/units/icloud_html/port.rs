//! Rust port of HTML visible-text stripping, data-URI decoding, JS string unescaping,
//! Chinese timestamp parsing, and URL limit rewriting from
//! `sms_tool/providers/mailbox_icloud_url.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::Value;
use sha2::{Digest, Sha256};
use sms_py_common::pytext::{py_is_space, py_str_or_empty, py_trim};

use crate::html_common::html_unescape;
use crate::units::mail_otp::port::{
    ParsedDateTime, PickOtpError, ResolvedTs, days_in_month as civil_days_in_month,
    extract_str as extract_otp_str, parse_iso_datetime, resolve_iso_ts,
};

const HEX: &[u8; 16] = b"0123456789ABCDEF";
const HEX_LOWER: &[u8; 16] = b"0123456789abcdef";
const API_OTP_SUBJECT: &str = "Your temporary ChatGPT verification code";

fn comment_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
    RE.get_or_init(|| Regex::new(r"(?s)<!--.*?-->").expect("valid regex"))
}

fn noise_block_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?is)<(?:head|style|script|noscript|svg)\b[^>]*>.*?</(?:head|style|script|noscript|svg)>",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex")
    })
}

fn block_break_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)(?:</(?:p|div|tr|li|h[1-6]|section|article|blockquote|pre|td|th)>|<br\s*/?>|<hr\s*/?>)",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex")
    })
}

fn tag_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
    RE.get_or_init(|| Regex::new(r"<[^>]+>").expect("valid regex"))
}

fn cn_time_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"([0-9]{4})\s*年\s*([0-9]{1,2})\s*月\s*([0-9]{1,2})\s*日\s*([0-9]{1,2})\s*:\s*([0-9]{2})\s*:\s*([0-9]{2})",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex")
    })
}

#[inline]
fn is_py_line_break(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r'
            | '\u{000b}'
            | '\u{000c}'
            | '\u{001c}'
            | '\u{001d}'
            | '\u{001e}'
            | '\u{0085}'
            | '\u{2028}'
            | '\u{2029}'
    )
}

fn push_clean_line(line: &str, out: &mut String, has_lines: &mut bool) {
    let trimmed = py_trim(line);
    if trimmed.is_empty() {
        return;
    }
    if *has_lines {
        out.push('\n');
    }
    *has_lines = true;
    let mut in_space = false;
    for ch in trimmed.chars() {
        if py_is_space(ch) {
            if !in_space {
                out.push(' ');
                in_space = true;
            }
        } else {
            out.push(ch);
            in_space = false;
        }
    }
}

pub fn _strip_html_to_visible_text(raw_html: serde_json::Value) -> Result<String, String> {
    let src = py_str_or_empty(&raw_html);
    if src.is_empty() {
        return Ok(String::new());
    }
    let t1 = comment_re().replace_all(&src, " ");
    let t2 = noise_block_re().replace_all(&t1, " ");
    let t3 = block_break_re().replace_all(&t2, "\n");
    let t4 = tag_re().replace_all(&t3, " ");
    let unescaped = html_unescape(&t4);

    let mut out = String::with_capacity(unescaped.len());
    let mut has_lines = false;
    let mut line_start = 0usize;
    let mut chars = unescaped.char_indices().peekable();
    while let Some((idx, ch)) = chars.next() {
        if is_py_line_break(ch) {
            push_clean_line(&unescaped[line_start..idx], &mut out, &mut has_lines);
            if ch == '\r'
                && matches!(chars.peek(), Some(&(_, '\n')))
                && let Some((nl_idx, _)) = chars.next()
            {
                line_start = nl_idx + 1;
            } else {
                line_start = idx + ch.len_utf8();
            }
        }
    }
    if line_start < unescaped.len() {
        push_clean_line(&unescaped[line_start..], &mut out, &mut has_lines);
    }
    Ok(out)
}

#[inline]
fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn days_in_month(year: u32, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if (year.is_multiple_of(4) && !year.is_multiple_of(100)) || year.is_multiple_of(400) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

pub fn _latest_mail_received_at(value: serde_json::Value) -> Result<String, String> {
    let text = match &value {
        Value::Null | Value::Bool(false) => "",
        Value::Number(n)
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) =>
        {
            ""
        }
        Value::Array(a) if a.is_empty() => "",
        Value::Object(o) if o.is_empty() => "",
        Value::String(s) => s.as_str(),
        _ => return Err("TypeError: expected string or bytes-like object".to_string()),
    };
    if text.is_empty() {
        return Ok(String::new());
    }
    let Some(caps) = cn_time_re().captures(text) else {
        return Ok(String::new());
    };
    let year: u32 = caps[1].parse().unwrap_or(0);
    let month: u32 = caps[2].parse().unwrap_or(0);
    let day: u32 = caps[3].parse().unwrap_or(0);
    let hour: u32 = caps[4].parse().unwrap_or(99);
    let minute: u32 = caps[5].parse().unwrap_or(99);
    let second: u32 = caps[6].parse().unwrap_or(99);
    if !(1..=9999).contains(&year)
        || !(1..=12).contains(&month)
        || day == 0
        || day > days_in_month(year, month)
        || hour > 23
        || minute > 59
        || second > 59
    {
        return Ok(String::new());
    }
    Ok(format!(
        "{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}+08:00"
    ))
}

pub fn _decode_js_string(raw: String) -> Result<String, String> {
    let raw = raw.as_str();
    let mut wrapped = String::with_capacity(raw.len() + 2);
    wrapped.push('"');
    wrapped.push_str(raw);
    wrapped.push('"');
    if let Ok(decoded) = serde_json::from_str::<String>(&wrapped) {
        return Ok(decoded);
    }
    Ok(raw
        .replace("\\r\\n", "\n")
        .replace("\\\"", "\"")
        .replace("\\/", "/"))
}

fn quote_plus(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    for &b in s.as_bytes() {
        if b == b' ' {
            out.push('+');
        } else if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            out.push(b as char);
        } else {
            out.push('%');
            out.push(HEX[(b >> 4) as usize] as char);
            out.push(HEX[(b & 0x0f) as usize] as char);
        }
    }
    out
}

fn unquote_plus(s: &str) -> String {
    let bytes = s.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'+' {
            out.push(b' ');
            i += 1;
        } else if bytes[i] == b'%'
            && i + 2 < bytes.len()
            && let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2]))
        {
            out.push((hi << 4) | lo);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

pub fn _with_message_limit(url: String, limit: serde_json::Value) -> Result<String, String> {
    let url = url.as_str();
    let limit_int: i64 = match &limit {
        Value::Null | Value::Bool(false) => 25,
        Value::Bool(true) => 1,
        Value::Array(a) if a.is_empty() => 25,
        Value::Object(o) if o.is_empty() => 25,
        Value::Number(n) => {
            let v = n
                .as_i64()
                .or_else(|| n.as_f64().map(|f| f as i64))
                .unwrap_or(25);
            if v == 0 { 25 } else { v }
        }
        Value::String(s) => {
            if s.is_empty() {
                25
            } else {
                let t = py_trim(s);
                let v = t.parse::<i64>().map_err(|e| format!("ValueError: {e}"))?;
                if v == 0 { 25 } else { v }
            }
        }
        _ => return Err("TypeError: invalid limit".to_string()),
    };
    let clamped = limit_int.clamp(1, 50);

    // Exact `urllib.parse.urlsplit` decomposition: CPython strips only leading unsafe bytes (<= 0x20)
    // and strips embedded CR/LF/TAB characters.
    let trimmed = url.trim_start_matches(|c: char| (c as u32) <= 0x20);
    let cleaned: String = trimmed
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let s = cleaned.as_str();
    let (scheme, rest) = if let Some(idx) = s.find(':') {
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
    let (before_frag, fragment) = rest.split_once('#').unwrap_or((rest, ""));
    let (before_query, query_raw) = before_frag.split_once('?').unwrap_or((before_frag, ""));
    let (netloc, path) = if let Some(after) = before_query.strip_prefix("//") {
        match after.find('/') {
            Some(pos) => (&after[..pos], &after[pos..]),
            None => (after, ""),
        }
    } else {
        ("", before_query)
    };

    // Ordered dict of query params (parse_qsl(keep_blank_values=True))
    let mut pairs: Vec<(String, String)> = Vec::new();
    if !query_raw.is_empty() {
        for segment in query_raw.split('&') {
            if segment.is_empty() {
                continue;
            }
            let (k_raw, v_raw) = segment.split_once('=').unwrap_or((segment, ""));
            let k = unquote_plus(k_raw);
            let v = unquote_plus(v_raw);
            if let Some(existing) = pairs.iter_mut().find(|(ek, _)| ek == &k) {
                existing.1 = v;
            } else {
                pairs.push((k, v));
            }
        }
    }
    let n_val = clamped.to_string();
    if let Some(existing) = pairs.iter_mut().find(|(ek, _)| ek == "n") {
        existing.1 = n_val;
    } else {
        pairs.push(("n".to_string(), n_val));
    }

    let mut encoded_query = String::new();
    for (idx, (k, v)) in pairs.iter().enumerate() {
        if idx > 0 {
            encoded_query.push('&');
        }
        encoded_query.push_str(&quote_plus(k));
        encoded_query.push('=');
        encoded_query.push_str(&quote_plus(v));
    }

    // urlunsplit((scheme, netloc, path, query, fragment))
    let mut out = String::with_capacity(url.len() + 16);
    if !netloc.is_empty() || (!scheme.is_empty() && path.starts_with("//")) {
        if !scheme.is_empty() {
            out.push_str(&scheme);
            out.push(':');
        }
        out.push_str("//");
        out.push_str(netloc);
        if !path.is_empty() && !path.starts_with('/') {
            out.push('/');
        }
        out.push_str(path);
    } else {
        if !scheme.is_empty() {
            out.push_str(&scheme);
            out.push(':');
        }
        out.push_str(path);
    }
    if !encoded_query.is_empty() {
        out.push('?');
        out.push_str(&encoded_query);
    }
    if !fragment.is_empty() {
        out.push('#');
        out.push_str(fragment);
    }
    Ok(out)
}

const SPA_CREDENTIAL_KEYS: [&str; 6] = ["key", "token", "auth_code", "auth", "secret", "password"];

struct SplitUrl {
    scheme: String,
    netloc: String,
    query: String,
    fragment: String,
}

fn py_urlsplit(raw: &str) -> SplitUrl {
    let trimmed = raw.trim_start_matches(|c: char| (c as u32) <= 0x20);
    let cleaned: String = trimmed
        .chars()
        .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
        .collect();
    let s = cleaned.as_str();
    let (scheme, rest) = if let Some(idx) = s.find(':') {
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
    let (before_frag, fragment) = rest.split_once('#').unwrap_or((rest, ""));
    let (before_query, query) = before_frag.split_once('?').unwrap_or((before_frag, ""));
    let netloc = if let Some(after) = before_query.strip_prefix("//") {
        match after.find('/') {
            Some(pos) => &after[..pos],
            None => after,
        }
    } else {
        ""
    };
    SplitUrl {
        scheme,
        netloc: netloc.to_string(),
        query: query.to_string(),
        fragment: fragment.to_string(),
    }
}

fn netloc_host_port(netloc: &str) -> Result<(String, Option<u16>), String> {
    if netloc.is_empty() {
        return Ok((String::new(), None));
    }
    let hostinfo = match netloc.rfind('@') {
        Some(pos) => &netloc[pos + 1..],
        None => netloc,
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

    let port = if port_str.is_empty() {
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
    Ok((host, port))
}

pub fn _same_origin(base_url: String, candidate_url: String) -> Result<bool, String> {
    let left = py_urlsplit(&base_url);
    let right = py_urlsplit(&candidate_url);
    if left.scheme != right.scheme {
        return Ok(false);
    }
    let (lh, lp) = netloc_host_port(&left.netloc)?;
    let (rh, rp) = netloc_host_port(&right.netloc)?;
    if lh != rh {
        return Ok(false);
    }
    let default_port = match left.scheme.as_str() {
        "http" => Some(80u16),
        "https" => Some(443u16),
        _ => None,
    };
    let lp_eff = match lp {
        Some(p) if p > 0 => Some(p),
        _ => default_port,
    };
    let rp_eff = match rp {
        Some(p) if p > 0 => Some(p),
        _ => default_port,
    };
    Ok(lp_eff == rp_eff)
}

fn parse_url_params(raw: &str) -> Vec<(String, String)> {
    let mut text = py_trim(raw);
    if let Some((_, after)) = text.split_once('?') {
        text = after;
    } else if text.starts_with('/') {
        return Vec::new();
    }
    let mut pairs: Vec<(String, String)> = Vec::new();
    if text.is_empty() {
        return pairs;
    }
    for segment in text.split('&') {
        if segment.is_empty() {
            continue;
        }
        let (k_raw, v_raw) = segment.split_once('=').unwrap_or((segment, ""));
        let k_decoded = unquote_plus(k_raw);
        if k_decoded.is_empty() {
            continue;
        }
        let k = py_trim(&k_decoded).to_lowercase();
        let v = py_trim(&unquote_plus(v_raw)).to_string();
        if let Some(existing) = pairs.iter_mut().find(|(ek, _)| ek == &k) {
            existing.1 = v;
        } else {
            pairs.push((k, v));
        }
    }
    pairs
}

fn get_param<'a>(pairs: &'a [(String, String)], key: &str) -> Option<&'a str> {
    pairs
        .iter()
        .find(|(k, _)| k == key)
        .map(|(_, v)| v.as_str())
        .filter(|v| !v.is_empty())
}

pub fn _extract_url_credentials(
    url: String,
    fallback_email: String,
) -> Result<(String, String, bool), String> {
    let parsed = py_urlsplit(&url);
    let frag_params = parse_url_params(&parsed.fragment);
    let query_params = parse_url_params(&parsed.query);
    let email = if let Some(e) = get_param(&frag_params, "email") {
        e.to_lowercase()
    } else if let Some(e) = get_param(&query_params, "email") {
        e.to_lowercase()
    } else {
        py_trim(&fallback_email).to_lowercase()
    };
    for field in SPA_CREDENTIAL_KEYS {
        if let Some(val) = get_param(&frag_params, field) {
            return Ok((email, val.to_string(), true));
        }
    }
    for field in SPA_CREDENTIAL_KEYS {
        if let Some(val) = get_param(&query_params, field) {
            return Ok((email, val.to_string(), false));
        }
    }
    Ok((email, String::new(), false))
}

struct YangyangRegexes {
    detail_base: Regex,
    detail_suffix: Regex,
    page_base: Regex,
}

fn yangyang_re() -> &'static YangyangRegexes {
    static RE: OnceLock<YangyangRegexes> = OnceLock::new();
    RE.get_or_init(|| YangyangRegexes {
        detail_base: Regex::new(
            r#"var[\s\x1c-\x1f]+detailBase[\s\x1c-\x1f]*=[\s\x1c-\x1f]*['"]([^'"]+)['"]"#,
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
        detail_suffix: Regex::new(
            r#"var[\s\x1c-\x1f]+detailSuffix[\s\x1c-\x1f]*=[\s\x1c-\x1f]*['"]([^'"]+)['"]"#,
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
        page_base: Regex::new(
            r#"var[\s\x1c-\x1f]+pageBase[\s\x1c-\x1f]*=[\s\x1c-\x1f]*['"]([^'"]+)['"]"#,
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
    })
}

pub fn _yangyang_api_paths(text: String) -> Result<Option<(String, String, String)>, String> {
    let regs = yangyang_re();
    let Some(db) = regs.detail_base.captures(&text) else {
        return Ok(None);
    };
    let Some(ds) = regs.detail_suffix.captures(&text) else {
        return Ok(None);
    };
    let Some(pb) = regs.page_base.captures(&text) else {
        return Ok(None);
    };
    Ok(Some((
        db[1].to_string(),
        ds[1].to_string(),
        pb[1].to_string(),
    )))
}

// ---------------------------------------------------------------------------
// A1: Card HTML parser & generic HTML fallback (sms_tool/providers/mailbox_icloud_url.py)
// ---------------------------------------------------------------------------

fn otp_context_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(
            r"(?i)openai|chatgpt|login[\s\x1c-\x1f]+code|verification[\s\x1c-\x1f]+code|temporary[\s\x1c-\x1f]+code|临时.{0,12}代码|登录.{0,12}代码|验证码",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex")
    })
}

fn generic_sender_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\b[a-z0-9._%+\-]+@(?:[a-z0-9\-]+\.)*(?:openai|chatgpt)\.com\b")
            // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
            .expect("valid regex")
    })
}

struct GenericTsPatterns {
    iso_tz: Regex,
    rfc2822: Regex,
    naive_space: Regex,
}

fn generic_ts_patterns() -> &'static GenericTsPatterns {
    static RE: OnceLock<GenericTsPatterns> = OnceLock::new();
    RE.get_or_init(|| GenericTsPatterns {
        iso_tz: Regex::new(
            r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})\b",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
        rfc2822: Regex::new(
            r"(?i)\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),[\s\x1c-\x1f]+\d{1,2}[\s\x1c-\x1f]+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[\s\x1c-\x1f]+\d{4}[\s\x1c-\x1f]+\d{2}:\d{2}:\d{2}[\s\x1c-\x1f]+[+-]\d{4}\b",
        )
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        .expect("valid regex"),
        naive_space: Regex::new(r"\b\d{4}-\d{2}-\d{2}[\s\x1c-\x1f]+\d{2}:\d{2}:\d{2}\b")
            // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
            .expect("valid regex"),
    })
}

fn clean_text_str(value: &str) -> String {
    let trimmed = py_trim(value);
    if trimmed.is_empty() {
        return String::new();
    }
    let mut out = String::with_capacity(trimmed.len());
    let mut in_space = false;
    for ch in trimmed.chars() {
        if py_is_space(ch) {
            if !in_space {
                out.push(' ');
                in_space = true;
            }
        } else {
            out.push(ch);
            in_space = false;
        }
    }
    out
}

fn take_chars(s: &str, max_chars: usize) -> String {
    match s.char_indices().nth(max_chars) {
        Some((idx, _)) => s[..idx].to_string(),
        None => s.to_string(),
    }
}

fn sha256_hex24(input: &str) -> String {
    let digest = Sha256::digest(input.as_bytes());
    let mut out = String::with_capacity(24);
    for &b in &digest[..12] {
        out.push(HEX_LOWER[(b >> 4) as usize] as char);
        out.push(HEX_LOWER[(b & 0x0f) as usize] as char);
    }
    out
}

fn month_abbr_to_num(s: &str) -> Option<u32> {
    if s.len() < 3 {
        return None;
    }
    match s[..3].to_ascii_lowercase().as_str() {
        "jan" => Some(1),
        "feb" => Some(2),
        "mar" => Some(3),
        "apr" => Some(4),
        "may" => Some(5),
        "jun" => Some(6),
        "jul" => Some(7),
        "aug" => Some(8),
        "sep" => Some(9),
        "oct" => Some(10),
        "nov" => Some(11),
        "dec" => Some(12),
        _ => None,
    }
}

fn parse_rfc2822_datetime(raw: &str) -> Option<ParsedDateTime> {
    let trimmed = py_trim(raw);
    if trimmed.is_empty() {
        return None;
    }
    let tokens: Vec<&str> = trimmed.split_whitespace().collect();
    if tokens.len() < 4 {
        return None;
    }
    let mut idx = 0usize;
    let first_clean = tokens[0].trim_end_matches(',');
    if matches!(
        first_clean.to_ascii_lowercase().as_str(),
        "mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun"
    ) {
        idx = 1;
    }
    if tokens.len() < idx + 4 {
        return None;
    }
    let day_tok = tokens[idx].trim_end_matches(',');
    let mon_tok = tokens[idx + 1];
    let (day, month) = if let Ok(d) = day_tok.parse::<u32>() {
        (d, month_abbr_to_num(mon_tok)?)
    } else {
        (mon_tok.parse::<u32>().ok()?, month_abbr_to_num(day_tok)?)
    };
    let mut year = tokens[idx + 2].parse::<i32>().ok()?;
    if year < 100 {
        year += if year > 68 { 1900 } else { 2000 };
    }
    if !(1..=9999).contains(&year) || day < 1 || day > civil_days_in_month(year, month) {
        return None;
    }
    let time_parts: Vec<&str> = tokens[idx + 3].split(':').collect();
    if time_parts.len() != 2 && time_parts.len() != 3 {
        return None;
    }
    let hour = time_parts[0].parse::<u32>().ok()?;
    let minute = time_parts[1].parse::<u32>().ok()?;
    let second = if time_parts.len() == 3 {
        time_parts[2].parse::<u32>().ok()?
    } else {
        0
    };
    if hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    let tz_offset_secs = if let Some(&tz) = tokens.get(idx + 4) {
        let tz_clean = tz.trim_matches(|c| c == '(' || c == ')');
        if tz_clean == "-0000" {
            // Python `email.utils.parsedate_to_datetime` returns a naive datetime for `-0000`.
            None
        } else if tz_clean.len() == 5
            && (tz_clean.starts_with('+') || tz_clean.starts_with('-'))
            && tz_clean[1..].bytes().all(|b| b.is_ascii_digit())
        {
            let sign: i32 = if tz_clean.starts_with('-') { -1 } else { 1 };
            let hh = tz_clean[1..3].parse::<i32>().ok()?;
            let mm = tz_clean[3..5].parse::<i32>().ok()?;
            if hh > 23 || mm > 59 {
                return None;
            }
            Some(sign * (hh * 3600 + mm * 60))
        } else {
            match tz_clean.to_ascii_uppercase().as_str() {
                "UT" | "UTC" | "GMT" | "Z" => Some(0),
                "EDT" => Some(-4 * 3600),
                "EST" | "CDT" => Some(-5 * 3600),
                "CST" | "MDT" => Some(-6 * 3600),
                "MST" | "PDT" => Some(-7 * 3600),
                "PST" => Some(-8 * 3600),
                _ => None,
            }
        }
    } else {
        None
    };
    Some(ParsedDateTime {
        year,
        month,
        day,
        hour,
        minute,
        second,
        microsecond: 0,
        tz_offset_secs,
    })
}

fn iso_datetime_str(value: &str) -> String {
    let text = py_trim(value);
    if text.is_empty() {
        return String::new();
    }
    if let Some(dt) = parse_rfc2822_datetime(text) {
        return dt.format_iso();
    }
    if let Some(dt) = parse_iso_datetime(text) {
        return dt.format_iso();
    }
    String::new()
}

fn resolve_iso_ts_with<F>(iso: &str, resolve_naive: &mut F) -> Result<i64, PickOtpError>
where
    F: FnMut(ParsedDateTime) -> Result<i64, PickOtpError>,
{
    if iso.is_empty() {
        return Ok(0);
    }
    match resolve_iso_ts(iso) {
        ResolvedTs::Aware(ts) => Ok(ts),
        ResolvedTs::Naive(dt) => resolve_naive(dt),
        ResolvedTs::Invalid => Ok(0),
    }
}

#[inline]
fn is_void_html_tag(tag: &str) -> bool {
    matches!(
        tag,
        "area"
            | "base"
            | "br"
            | "col"
            | "embed"
            | "hr"
            | "img"
            | "input"
            | "link"
            | "meta"
            | "param"
            | "source"
            | "track"
            | "wbr"
    )
}

#[derive(Default)]
struct CardFields {
    sender: Vec<String>,
    subject: Vec<String>,
    received_at: Vec<String>,
    body: Vec<String>,
}

struct ParsedCard {
    sender: String,
    subject: String,
    received_at: String,
    body: String,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum FieldKind {
    Sender,
    Subject,
    ReceivedAt,
    Body,
}

struct CardParserState {
    depth: usize,
    card_depth: Option<usize>,
    card_tag: String,
    field_depth: Option<usize>,
    field_tag: String,
    field: Option<FieldKind>,
    ignored_tags: Vec<String>,
    current: Option<CardFields>,
    cards: Vec<ParsedCard>,
}

impl CardParserState {
    fn new() -> Self {
        Self {
            depth: 0,
            card_depth: None,
            card_tag: String::new(),
            field_depth: None,
            field_tag: String::new(),
            field: None,
            ignored_tags: Vec::new(),
            current: None,
            cards: Vec::new(),
        }
    }

    fn push_field(&mut self, text: String) {
        let Some(cur) = self.current.as_mut() else {
            return;
        };
        let Some(field) = self.field else {
            return;
        };
        match field {
            FieldKind::Sender => cur.sender.push(text),
            FieldKind::Subject => cur.subject.push(text),
            FieldKind::ReceivedAt => cur.received_at.push(text),
            FieldKind::Body => cur.body.push(text),
        }
    }

    fn handle_starttag(&mut self, tag: &str, class_attr: Option<&str>) {
        if self.current.is_some() && self.field.is_some() && tag.contains('@') {
            self.push_field(format!("<{tag}>"));
            return;
        }
        let classes: Vec<&str> = class_attr
            .map(|c| c.split(py_is_space).filter(|s| !s.is_empty()).collect())
            .unwrap_or_default();
        if tag == "script" || tag == "style" {
            self.ignored_tags.push(tag.to_string());
        }
        let is_card = (tag == "div" && classes.contains(&"card"))
            || (tag == "article" && classes.contains(&"mail-card"));
        if is_card && self.current.is_none() {
            self.card_depth = Some(self.depth);
            self.card_tag = tag.to_string();
            self.current = Some(CardFields::default());
        } else if self.current.is_some() && self.field.is_none() {
            const FIELD_MAP: [(&str, FieldKind); 8] = [
                ("fr", FieldKind::Sender),
                ("su", FieldKind::Subject),
                ("dt", FieldKind::ReceivedAt),
                ("bd", FieldKind::Body),
                ("meta", FieldKind::Sender),
                ("subject", FieldKind::Subject),
                ("date", FieldKind::ReceivedAt),
                ("body", FieldKind::Body),
            ];
            for (css, kind) in FIELD_MAP {
                if classes.contains(&css) {
                    self.field = Some(kind);
                    self.field_depth = Some(self.depth);
                    self.field_tag = tag.to_string();
                    break;
                }
            }
        }
        if !is_void_html_tag(tag) {
            self.depth += 1;
        }
    }

    fn handle_endtag(&mut self, tag: &str) {
        if self.current.is_some() && self.field.is_some() && tag.contains('@') {
            return;
        }
        if (tag == "script" || tag == "style")
            && !self.ignored_tags.is_empty()
            && let Some(pos) = self.ignored_tags.iter().rposition(|t| t == tag)
        {
            self.ignored_tags.remove(pos);
        }
        if !is_void_html_tag(tag) {
            self.depth = self.depth.saturating_sub(1);
        }
        if self.field.is_some() && self.field_tag == tag && self.field_depth == Some(self.depth) {
            self.field = None;
            self.field_depth = None;
            self.field_tag.clear();
        }
        if self.current.is_some()
            && self.card_tag == tag
            && self.card_depth == Some(self.depth)
            && let Some(cur) = self.current.take()
        {
            self.cards.push(ParsedCard {
                sender: clean_text_str(&cur.sender.join(" ")),
                subject: clean_text_str(&cur.subject.join(" ")),
                received_at: clean_text_str(&cur.received_at.join(" ")),
                body: clean_text_str(&cur.body.join(" ")),
            });
            self.card_depth = None;
            self.card_tag.clear();
        }
    }

    fn handle_data(&mut self, data: &str) {
        if self.current.is_none() || self.field.is_none() || !self.ignored_tags.is_empty() {
            return;
        }
        if !py_trim(data).is_empty() {
            self.push_field(data.to_string());
        }
    }
}

fn is_tag_name_char(b: u8) -> bool {
    !matches!(b, b'\t' | b'\n' | b'\r' | 0x0c | b' ' | b'/' | b'>' | 0x00)
}

fn parse_card_html(input: &str) -> Vec<ParsedCard> {
    let mut state = CardParserState::new();
    let bytes = input.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    let mut cdata_elem: Option<&'static str> = None;

    while i < len {
        if let Some(elem) = cdata_elem {
            let mut found_end: Option<(usize, usize)> = None;
            let mut scan = i;
            while scan + 2 + elem.len() < len {
                let Some(rel) = memchr::memchr(b'<', &bytes[scan..]) else {
                    break;
                };
                let pos = scan + rel;
                if pos + 2 + elem.len() <= len
                    && bytes[pos + 1] == b'/'
                    && input[pos + 2..pos + 2 + elem.len()].eq_ignore_ascii_case(elem)
                {
                    let mut after = pos + 2 + elem.len();
                    while after < len && matches!(bytes[after], b' ' | b'\t' | b'\r' | b'\n' | 0x0c)
                    {
                        after += 1;
                    }
                    if after < len && bytes[after] == b'>' {
                        found_end = Some((pos, after + 1));
                        break;
                    }
                }
                scan = pos + 1;
            }
            if let Some((_, end_after)) = found_end {
                state.handle_endtag(elem);
                cdata_elem = None;
                i = end_after;
            } else {
                break;
            }
            continue;
        }

        let Some(rel_lt) = memchr::memchr(b'<', &bytes[i..]) else {
            let text = html_unescape(&input[i..]);
            state.handle_data(&text);
            break;
        };
        if rel_lt > 0 {
            let text = html_unescape(&input[i..i + rel_lt]);
            state.handle_data(&text);
            i += rel_lt;
        }
        if i + 1 >= len {
            state.handle_data("<");
            break;
        }

        let next = bytes[i + 1];
        // Comment <!-- ... -->
        if bytes[i..].starts_with(b"<!--") {
            if let Some(end_rel) = input[i + 4..].find("-->") {
                i = i + 4 + end_rel + 3;
            } else {
                break;
            }
            continue;
        }
        // Declaration <!...> or PI <?...>
        if next == b'!' || next == b'?' {
            if let Some(gt_rel) = memchr::memchr(b'>', &bytes[i + 2..]) {
                i = i + 2 + gt_rel + 1;
            } else {
                break;
            }
            continue;
        }
        // End tag </tag...>
        if next == b'/' {
            if i + 2 < len && bytes[i + 2].is_ascii_alphabetic() {
                let mut name_end = i + 3;
                while name_end < len && is_tag_name_char(bytes[name_end]) {
                    name_end += 1;
                }
                let tag_lower = input[i + 2..name_end].to_ascii_lowercase();
                if let Some(gt_rel) = memchr::memchr(b'>', &bytes[name_end..]) {
                    state.handle_endtag(&tag_lower);
                    i = name_end + gt_rel + 1;
                    continue;
                } else {
                    break;
                }
            }
            if let Some(gt_rel) = memchr::memchr(b'>', &bytes[i + 2..]) {
                i = i + 2 + gt_rel + 1;
                continue;
            }
            state.handle_data(&html_unescape(&input[i..]));
            break;
        }
        // Start tag <tag ...>
        if next.is_ascii_alphabetic() {
            let name_start = i + 1;
            let mut name_end = name_start + 1;
            while name_end < len && is_tag_name_char(bytes[name_end]) {
                name_end += 1;
            }
            let tag_lower = input[name_start..name_end].to_ascii_lowercase();

            // Scan attributes up to '>'
            let mut j = name_end;
            let mut class_val: Option<String> = None;
            let mut closed = false;
            let mut self_closing = false;
            while j < len {
                while j < len && matches!(bytes[j], b' ' | b'\t' | b'\r' | b'\n' | 0x0c) {
                    j += 1;
                }
                if j >= len {
                    break;
                }
                if bytes[j] == b'>' {
                    closed = true;
                    break;
                }
                if bytes[j] == b'/' {
                    if j + 1 < len && bytes[j + 1] == b'>' {
                        self_closing = true;
                        closed = true;
                        j += 1;
                        break;
                    }
                    j += 1;
                    continue;
                }
                let attr_start = j;
                while j < len
                    && !matches!(
                        bytes[j],
                        b'=' | b'>' | b'/' | b' ' | b'\t' | b'\r' | b'\n' | 0x0c
                    )
                {
                    j += 1;
                }
                let attr_name = &input[attr_start..j];
                while j < len && matches!(bytes[j], b' ' | b'\t' | b'\r' | b'\n' | 0x0c) {
                    j += 1;
                }
                let mut val: Option<String> = None;
                if j < len && bytes[j] == b'=' {
                    j += 1;
                    while j < len && matches!(bytes[j], b' ' | b'\t' | b'\r' | b'\n' | 0x0c) {
                        j += 1;
                    }
                    if j < len && (bytes[j] == b'"' || bytes[j] == b'\'') {
                        let q = bytes[j];
                        j += 1;
                        let val_start = j;
                        while j < len && bytes[j] != q {
                            j += 1;
                        }
                        val = Some(html_unescape(&input[val_start..j]));
                        if j < len {
                            j += 1;
                        }
                    } else {
                        let val_start = j;
                        while j < len
                            && !matches!(bytes[j], b'>' | b' ' | b'\t' | b'\r' | b'\n' | 0x0c)
                        {
                            j += 1;
                        }
                        val = Some(html_unescape(&input[val_start..j]));
                    }
                }
                if attr_name.eq_ignore_ascii_case("class") {
                    class_val = val;
                }
            }
            if !closed {
                break;
            }
            state.handle_starttag(&tag_lower, class_val.as_deref());
            if self_closing {
                state.handle_endtag(&tag_lower);
            } else if tag_lower == "script" {
                cdata_elem = Some("script");
            } else if tag_lower == "style" {
                cdata_elem = Some("style");
            }
            i = j + 1;
            continue;
        }

        // Literal '<' not starting a tag
        state.handle_data("<");
        i += 1;
    }

    state.cards
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct IcloudMessage {
    pub id: String,
    pub subject: String,
    pub sender: String,
    pub received_datetime: String,
    pub body_preview: String,
    pub body_content: String,
    pub to_email: String,
}

fn build_icloud_message(
    email: &str,
    message_id: String,
    subject: &str,
    sender: String,
    received_at: &str,
    body: String,
) -> Result<IcloudMessage, String> {
    let combined = format!("{subject}\n{body}");
    let normalized_subject =
        if !extract_otp_str(&combined)?.is_empty() && otp_context_re().is_match(&combined) {
            py_trim(&format!("{subject} login code")).to_string()
        } else {
            subject.to_string()
        };
    let received_datetime = iso_datetime_str(received_at);
    let body_preview = take_chars(&clean_text_str(&body), 1000);
    Ok(IcloudMessage {
        id: message_id,
        subject: normalized_subject,
        sender,
        received_datetime,
        body_preview,
        body_content: body,
        to_email: email.to_string(),
    })
}

pub fn parse_card_messages_with_resolver<F>(
    text: &str,
    email: &str,
    limit: i64,
    mut resolve_naive: F,
) -> Result<Vec<IcloudMessage>, PickOtpError>
where
    F: FnMut(ParsedDateTime) -> Result<i64, PickOtpError>,
{
    let cards = parse_card_html(text);
    let mut keyed: Vec<(i64, ParsedCard)> = Vec::with_capacity(cards.len());
    for card in cards {
        let iso = iso_datetime_str(&card.received_at);
        let ts = resolve_iso_ts_with(&iso, &mut resolve_naive)?;
        keyed.push((ts, card));
    }
    // Stable sort descending by received_ts (matching Python `sorted(..., reverse=True)`).
    keyed.sort_by_key(|item| std::cmp::Reverse(item.0));
    let eff = if limit == 0 { 25 } else { limit };
    let clamped = eff.clamp(1, 50) as usize;
    let mut out = Vec::with_capacity(clamped.min(keyed.len()));
    for (_, card) in keyed.into_iter().take(clamped) {
        let digest = sha256_hex24(&format!(
            "{}\n{}\n{}",
            card.subject, card.received_at, card.body
        ));
        let msg = build_icloud_message(
            email,
            digest,
            &card.subject,
            card.sender,
            &card.received_at,
            card.body,
        )
        .map_err(PickOtpError::Message)?;
        out.push(msg);
    }
    Ok(out)
}

fn strip_html_visible_str(src: &str) -> String {
    if src.is_empty() {
        return String::new();
    }
    let t1 = comment_re().replace_all(src, " ");
    let t2 = noise_block_re().replace_all(&t1, " ");
    let t3 = block_break_re().replace_all(&t2, "\n");
    let t4 = tag_re().replace_all(&t3, " ");
    let unescaped = html_unescape(&t4);

    let mut out = String::with_capacity(unescaped.len());
    let mut has_lines = false;
    let mut line_start = 0usize;
    let mut chars = unescaped.char_indices().peekable();
    while let Some((idx, ch)) = chars.next() {
        if is_py_line_break(ch) {
            push_clean_line(&unescaped[line_start..idx], &mut out, &mut has_lines);
            if ch == '\r'
                && matches!(chars.peek(), Some(&(_, '\n')))
                && let Some((nl_idx, _)) = chars.next()
            {
                line_start = nl_idx + 1;
            } else {
                line_start = idx + ch.len_utf8();
            }
        }
    }
    if line_start < unescaped.len() {
        push_clean_line(&unescaped[line_start..], &mut out, &mut has_lines);
    }
    out
}

fn extract_generic_timestamp_with<F>(
    visible_text: &str,
    resolve_naive: &mut F,
) -> Result<String, PickOtpError>
where
    F: FnMut(ParsedDateTime) -> Result<i64, PickOtpError>,
{
    let pats = generic_ts_patterns();
    let mut best_ts: i64 = 0;
    let mut best_iso = String::new();

    for pat in [&pats.iso_tz, &pats.rfc2822, &pats.naive_space] {
        for m in pat.find_iter(visible_text) {
            let iso = iso_datetime_str(m.as_str());
            if iso.is_empty() {
                continue;
            }
            let ts = resolve_iso_ts_with(&iso, resolve_naive)?;
            if ts >= best_ts {
                best_ts = ts;
                best_iso = iso;
            }
        }
    }
    for m in cn_time_re().find_iter(visible_text) {
        let iso = _latest_mail_received_at(Value::String(m.as_str().to_string()))
            .map_err(PickOtpError::Message)?;
        if iso.is_empty() {
            continue;
        }
        let ts = resolve_iso_ts_with(&iso, resolve_naive)?;
        if ts >= best_ts {
            best_ts = ts;
            best_iso = iso;
        }
    }
    Ok(best_iso)
}

pub fn parse_generic_html_messages_with_resolver<F>(
    text: &str,
    email: &str,
    mut resolve_naive: F,
) -> Result<Vec<IcloudMessage>, PickOtpError>
where
    F: FnMut(ParsedDateTime) -> Result<i64, PickOtpError>,
{
    let visible = strip_html_visible_str(text);
    if visible.is_empty() || !otp_context_re().is_match(&visible) {
        return Ok(Vec::new());
    }
    let code = extract_otp_str(&visible).map_err(PickOtpError::Message)?;
    if code.is_empty() {
        return Ok(Vec::new());
    }
    let received_at = extract_generic_timestamp_with(&visible, &mut resolve_naive)?;
    let mut subject = API_OTP_SUBJECT.to_string();
    for line in visible.split('\n') {
        if otp_context_re().is_match(line) {
            subject = take_chars(line, 160);
            break;
        }
    }
    let sender = generic_sender_re()
        .find(&visible)
        .map(|m| m.as_str().to_string())
        .unwrap_or_default();
    let digest = sha256_hex24(&format!("generic-html:{code}\n{received_at}\n{subject}"));
    let body = take_chars(&visible, 4000);
    let msg = build_icloud_message(email, digest, &subject, sender, &received_at, body)
        .map_err(PickOtpError::Message)?;
    Ok(vec![msg])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn same_origin_and_credentials_work() {
        assert!(
            _same_origin(
                "https://mail.example:443/a".to_string(),
                "https://mail.example/b".to_string()
            )
            .unwrap()
        );
        assert_eq!(
            _extract_url_credentials(
                "https://mail.example/inbox#email=Alice@iCloud.com&key=k123".to_string(),
                "fb@icloud.com".to_string()
            )
            .unwrap(),
            ("alice@icloud.com".to_string(), "k123".to_string(), true)
        );
        assert_eq!(
            _yangyang_api_paths(
                "<script>var detailBase = '/api/d/'; var detailSuffix = '.json'; var pageBase = '/api/p/';</script>"
                    .to_string()
            )
            .unwrap(),
            Some((
                "/api/d/".to_string(),
                ".json".to_string(),
                "/api/p/".to_string()
            ))
        );
    }

    #[test]
    fn parses_card_and_generic_html_messages() {
        let html = r#"
        <div class="card">
          <div class="fr">OpenAI <noreply@openai.com></div>
          <div class="su">Your ChatGPT code</div>
          <div class="dt">2026-04-01T10:00:00Z</div>
          <div class="bd">Use code <b>482917</b> to verify.</div>
        </div>
        <article class="mail-card">
          <div class="meta">OpenAI</div>
          <div class="subject">Temporary verification code</div>
          <div class="date">2026-04-01T11:00:00Z</div>
          <div class="body"><style>.x{color:#123456}</style>Your ChatGPT code is 918273</div>
        </article>"#;
        let msgs = parse_card_messages_with_resolver(html, "u@icloud.com", 25, |_| {
            Err(PickOtpError::NeedNaiveFallback)
        })
        .expect("cards");
        assert_eq!(msgs.len(), 2);
        assert_eq!(msgs[0].received_datetime, "2026-04-01T11:00:00+00:00");
        assert_eq!(msgs[0].subject, "Temporary verification code login code");
        assert_eq!(msgs[1].sender, "OpenAI <noreply@openai.com>");

        let generic = "<html><body><p>noreply@openai.com</p><p>Your ChatGPT verification code is 654321 at 2026年04月01日 12:30:00</p></body></html>";
        let gmsgs = parse_generic_html_messages_with_resolver(generic, "u@icloud.com", |_| {
            Err(PickOtpError::NeedNaiveFallback)
        })
        .expect("generic");
        assert_eq!(gmsgs.len(), 1);
        assert_eq!(gmsgs[0].sender, "noreply@openai.com");
        assert_eq!(gmsgs[0].received_datetime, "2026-04-01T12:30:00+08:00");
    }
}
