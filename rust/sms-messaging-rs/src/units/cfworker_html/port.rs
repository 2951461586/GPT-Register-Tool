//! Rust port of HTML/CSS display-text cleaning and recursive email extraction
//! from `sms_tool/providers/cfworker_client.py`.

use std::collections::HashSet;
use std::sync::OnceLock;

use regex::Regex;
use serde_json::{Map, Value};
use sms_py_common::pytext::{py_is_space, py_str_or_empty, py_trim};

pub(crate) use crate::html_common::html_unescape;
use crate::units::imap_rfc822_parse::port::decode_rfc822_body;
use crate::units::mail_otp::port::civil_from_days;

fn otp_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // INFALLIBLE: static literal regex; compilation cannot fail
        Regex::new(r"(^|[^0-9])([0-9]{6})([^0-9]|$)").expect("valid regex")
    })
}

const CFWORKER_EMAIL_PATTERN: &str =
    r"(?i)[a-z0-9._%+\-\u{0130}\u{0131}]+@[a-z0-9.\-\u{0130}\u{0131}]+\.[a-z\u{0130}\u{0131}]{2,}";
const CFWORKER_EMAIL_FULL_PATTERN: &str =
    r"(?i)^[a-z0-9._%+\-\u{0130}\u{0131}]+@[a-z0-9.\-\u{0130}\u{0131}]+\.[a-z\u{0130}\u{0131}]{2,}$";

fn email_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // Python's `re.I` also folds U+0130/U+0131 into `[a-z]` (Unicode simple
        // lower/upper); Rust's `(?i)` covers U+017F/U+212A only, so the two
        // Turkish letters are spelled out to keep the match set identical.
        // INFALLIBLE: static literal regex; compilation cannot fail
        Regex::new(CFWORKER_EMAIL_PATTERN).expect("valid regex")
    })
}

fn email_full_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // INFALLIBLE: static literal regex; compilation cannot fail
        Regex::new(CFWORKER_EMAIL_FULL_PATTERN).expect("valid regex")
    })
}

fn html_detect_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // INFALLIBLE: static literal regex; compilation cannot fail
        Regex::new(r"(?is)<(?:html|body|div|table|p|span|strong|title|br)\b").expect("valid regex")
    })
}

fn simple_selector_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // INFALLIBLE: static literal regex; compilation cannot fail
        Regex::new(r"(?i)^(?:[#.]?[a-z][\w-]*)(?:\s*,\s*[#.]?[a-z][\w-]*)*$").expect("valid regex")
    })
}

fn at_media_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // INFALLIBLE: static literal regex; compilation cannot fail
        Regex::new(r"(?i)^@media\b").expect("valid regex")
    })
}

#[inline]
fn is_block_tag(tag: &str) -> bool {
    matches!(
        tag,
        "br" | "p"
            | "div"
            | "tr"
            | "li"
            | "table"
            | "section"
            | "article"
            | "h1"
            | "h2"
            | "h3"
            | "h4"
    )
}

#[inline]
fn is_skip_tag(tag: &str) -> bool {
    matches!(tag, "style" | "script" | "head")
}

#[inline]
fn is_cdata_tag(tag: &str) -> bool {
    matches!(tag, "style" | "script")
}

fn find_cdata_end(bytes: &[u8], from: usize, tag: &str) -> Option<(usize, usize)> {
    let tag_bytes = tag.as_bytes();
    let tlen = tag_bytes.len();
    let mut i = from;
    while i + 2 + tlen <= bytes.len() {
        if bytes[i] == b'<'
            && bytes[i + 1] == b'/'
            && bytes[i + 2..i + 2 + tlen].eq_ignore_ascii_case(tag_bytes)
        {
            let mut j = i + 2 + tlen;
            if j == bytes.len()
                || matches!(
                    bytes[j],
                    b'>' | b' ' | b'\t' | b'\n' | b'\r' | b'\x0c' | b'/'
                )
            {
                while j < bytes.len() && bytes[j] != b'>' {
                    j += 1;
                }
                if j < bytes.len() {
                    return Some((i, j + 1));
                }
            }
        }
        i += 1;
    }
    None
}

fn readable_html_parse(input: &str) -> String {
    let bytes = input.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len / 2 + 16);
    let mut skip_depth: usize = 0;
    let mut cdata_elem: Option<&'static str> = None;
    let mut i = 0usize;

    while i < len {
        if let Some(ctag) = cdata_elem {
            if let Some((_end_start, after_gt)) = find_cdata_end(bytes, i, ctag) {
                cdata_elem = None;
                skip_depth = skip_depth.saturating_sub(1);
                i = after_gt;
                continue;
            } else {
                break;
            }
        }

        // Fast-forward plain text to next '<'
        let text_start = i;
        while i < len && bytes[i] != b'<' {
            i += 1;
        }
        if i > text_start && skip_depth == 0 {
            let chunk = &input[text_start..i];
            if chunk.contains('&') {
                out.push_str(&html_unescape(chunk));
            } else {
                out.push_str(chunk);
            }
        }
        if i >= len {
            break;
        }

        // bytes[i] == b'<'
        if i + 4 <= len && &bytes[i..i + 4] == b"<!--" {
            if let Some(rel) = input[i + 4..].find("-->") {
                i = i + 4 + rel + 3;
                continue;
            } else {
                break;
            }
        }
        if i + 2 <= len && bytes[i + 1] == b'!' {
            if i + 9 <= len && bytes[i..i + 9].eq_ignore_ascii_case(b"<![cdata[") {
                if let Some(rel) = input[i + 9..].find("]]>") {
                    i = i + 9 + rel + 3;
                    continue;
                } else {
                    break;
                }
            }
            if let Some(rel) = input[i + 2..].find('>') {
                i = i + 2 + rel + 1;
                continue;
            } else {
                break;
            }
        }
        if i + 2 <= len && bytes[i + 1] == b'?' {
            if let Some(rel) = input[i + 2..].find('>') {
                i = i + 2 + rel + 1;
                continue;
            } else {
                break;
            }
        }

        // End tag `</name...>`
        if i + 2 < len && bytes[i + 1] == b'/' && bytes[i + 2].is_ascii_alphabetic() {
            let name_start = i + 2;
            let mut j = name_start;
            while j < len
                && !matches!(
                    bytes[j],
                    b'>' | b' ' | b'\t' | b'\n' | b'\r' | b'\x0c' | b'/'
                )
            {
                j += 1;
            }
            let tag_lower = input[name_start..j].to_ascii_lowercase();
            while j < len && bytes[j] != b'>' {
                j += 1;
            }
            if j < len {
                if is_skip_tag(&tag_lower) && skip_depth > 0 {
                    skip_depth -= 1;
                } else if skip_depth == 0 && is_block_tag(&tag_lower) {
                    out.push('\n');
                }
                i = j + 1;
                continue;
            } else {
                if skip_depth == 0 {
                    out.push_str(&html_unescape(&input[i..]));
                }
                break;
            }
        }

        // Start tag `<name ...>`
        if i + 1 < len && bytes[i + 1].is_ascii_alphabetic() {
            let name_start = i + 1;
            let mut j = name_start;
            while j < len
                && !matches!(
                    bytes[j],
                    b'>' | b' ' | b'\t' | b'\n' | b'\r' | b'\x0c' | b'/'
                )
            {
                j += 1;
            }
            let tag_lower = input[name_start..j].to_ascii_lowercase();
            // Scan attributes honoring quotes
            let mut quote: u8 = 0;
            while j < len {
                let b = bytes[j];
                if quote != 0 {
                    if b == quote {
                        quote = 0;
                    }
                } else if b == b'"' || b == b'\'' {
                    quote = b;
                } else if b == b'>' {
                    break;
                }
                j += 1;
            }
            if j < len {
                // Check self-closing `/>`
                let mut prev = j;
                while prev > name_start && bytes[prev - 1].is_ascii_whitespace() {
                    prev -= 1;
                }
                let self_closing = prev > name_start && bytes[prev - 1] == b'/';
                if is_skip_tag(&tag_lower) {
                    skip_depth += 1;
                    if !self_closing && is_cdata_tag(&tag_lower) {
                        cdata_elem = Some(if tag_lower == "script" {
                            "script"
                        } else {
                            "style"
                        });
                    }
                } else if skip_depth == 0 && is_block_tag(&tag_lower) {
                    out.push('\n');
                }
                if self_closing {
                    if is_skip_tag(&tag_lower) && skip_depth > 0 {
                        skip_depth -= 1;
                    } else if skip_depth == 0 && is_block_tag(&tag_lower) {
                        out.push('\n');
                    }
                }
                i = j + 1;
                continue;
            } else {
                // An unterminated start tag is incomplete input Python's HTMLParser drops.
                break;
            }
        }

        // Not a recognized tag — emit literal '<'
        if skip_depth == 0 {
            out.push('<');
        }
        i += 1;
    }

    out
}

fn strip_leading_css_str(text: &str) -> String {
    let bytes = text.as_bytes();
    let len = bytes.len();
    let mut position = 0usize;
    while position < len {
        let mut start = position;
        for (offset, ch) in text[position..].char_indices() {
            if !py_is_space(ch) {
                start = position + offset;
                break;
            }
            start = position + offset + ch.len_utf8();
        }
        if start >= len {
            break;
        }
        let Some(rel_open) = text[start..].find('{') else {
            break;
        };
        let opening = start + rel_open;
        if text[start..opening].chars().count() > 500 {
            break;
        }
        let selector = py_trim(&text[start..opening]);
        if !(simple_selector_re().is_match(selector) || at_media_re().is_match(selector)) {
            break;
        }
        let mut depth: i32 = 0;
        let mut closing: Option<usize> = None;
        for (idx, &b) in bytes[opening..].iter().enumerate() {
            if b == b'{' {
                depth += 1;
            } else if b == b'}' {
                depth -= 1;
                if depth == 0 {
                    closing = Some(opening + idx);
                    break;
                }
            }
        }
        let Some(close_idx) = closing else {
            break;
        };
        position = close_idx + 1;
    }
    if position > 0 {
        text[position..].to_string()
    } else {
        text.to_string()
    }
}

fn collapse_spaces_and_trim_line(line: &str, out: &mut String) {
    let trimmed = py_trim(line);
    let mut in_space = false;
    for ch in trimmed.chars() {
        if ch == ' ' || ch == '\t' {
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

pub fn _strip_leading_css(value: serde_json::Value) -> Result<String, String> {
    let text = py_str_or_empty(&value);
    Ok(strip_leading_css_str(&text))
}

pub fn _display_text(value: serde_json::Value) -> Result<String, String> {
    let mut text = py_str_or_empty(&value);
    if text.is_empty() {
        return Ok(String::new());
    }
    if html_detect_re().is_match(&text) {
        text = readable_html_parse(&text);
    }
    let unescaped = html_unescape(&text);
    let normalized = unescaped.replace("\r\n", "\n").replace('\r', "\n");
    let stripped = strip_leading_css_str(&normalized);

    let mut collapsed = String::with_capacity(stripped.len());
    let mut newline_run = 0usize;
    for (idx, line) in stripped.split('\n').enumerate() {
        if idx > 0 {
            newline_run += 1;
            if newline_run <= 2 {
                collapsed.push('\n');
            }
        }
        let before = collapsed.len();
        collapse_spaces_and_trim_line(line, &mut collapsed);
        if collapsed.len() > before {
            newline_run = 0;
        }
    }
    Ok(py_trim(&collapsed).to_string())
}

fn visit_emails(value: &Value, found: &mut Vec<String>) {
    match value {
        Value::Object(map) => {
            for key in ["email", "address", "mailbox", "account"] {
                if let Some(child) = map.get(key) {
                    let raw = py_trim(&py_str_or_empty(child)).to_lowercase();
                    if email_full_re().is_match(&raw) {
                        found.push(raw);
                    }
                }
            }
            for child in map.values() {
                visit_emails(child, found);
            }
        }
        Value::Array(arr) => {
            for child in arr {
                visit_emails(child, found);
            }
        }
        Value::String(s) => {
            for m in email_re().find_iter(s) {
                found.push(m.as_str().to_lowercase());
            }
        }
        _ => {}
    }
}

pub fn _extract_emails(data: serde_json::Value, domain: String) -> Result<Vec<String>, String> {
    let mut found = Vec::new();
    visit_emails(&data, &mut found);
    let suffix = if domain.is_empty() {
        String::new()
    } else {
        format!("@{domain}")
    };
    let mut unique = Vec::with_capacity(found.len());
    let mut seen: HashSet<String> = HashSet::with_capacity(found.len());
    for email in found {
        if !suffix.is_empty() && !email.ends_with(&suffix) {
            continue;
        }
        if seen.insert(email.clone()) {
            unique.push(email);
        }
    }
    Ok(unique)
}

// ---------------------------------------------------------------------------
// B8: Batch CFWorker message filter + normalizer
// ---------------------------------------------------------------------------

#[inline]
fn is_py_truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => {
            !(n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0))
        }
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(m) => !m.is_empty(),
    }
}

fn first_val<'a>(map: &'a Map<String, Value>, keys: &[&str]) -> Option<&'a Value> {
    for &key in keys {
        if let Some(val) = map.get(key) {
            match val {
                Value::Null => continue,
                Value::String(s) if s.is_empty() => continue,
                _ => return Some(val),
            }
        }
    }
    None
}

fn emails_from_value(value: &Value, out: &mut Vec<String>) {
    match value {
        Value::Object(map) => {
            if let Some(ea) = map.get("emailAddress") {
                emails_from_value(ea, out);
            }
            for key in ["address", "email", "mail", "value"] {
                if let Some(child) = map.get(key) {
                    emails_from_value(child, out);
                }
            }
        }
        Value::Array(items) => {
            for item in items {
                emails_from_value(item, out);
            }
        }
        other => {
            let text = py_str_or_empty(other);
            for m in email_re().find_iter(&text) {
                out.push(m.as_str().to_lowercase());
            }
        }
    }
}

fn message_recipients(msg: &Value) -> Result<Vec<String>, String> {
    let Some(map) = msg.as_object() else {
        return Ok(Vec::new());
    };
    let mut values = Vec::new();
    for key in [
        "to_address",
        "recipient",
        "mailbox",
        "email",
        "address",
        "to",
    ] {
        if let Some(v) = map.get(key) {
            emails_from_value(v, &mut values);
        }
    }
    // Python iterates ``msg.get(key) or ()``: a list yields its items, a string
    // yields single characters, a dict yields its keys, and any other truthy
    // value raises TypeError instead of being skipped.
    for key in ["toRecipients", "recipients"] {
        let Some(value) = map.get(key) else {
            continue;
        };
        if !is_py_truthy(value) {
            continue;
        }
        match value {
            Value::Array(items) => {
                for item in items {
                    emails_from_value(item, &mut values);
                }
            }
            Value::String(s) => {
                for ch in s.chars() {
                    emails_from_value(&Value::String(ch.to_string()), &mut values);
                }
            }
            Value::Object(obj) => {
                for key in obj.keys() {
                    emails_from_value(&Value::String(key.clone()), &mut values);
                }
            }
            _ => return Err(format!("TypeError: '{value}' object is not iterable")),
        }
    }
    let mut unique = Vec::with_capacity(values.len());
    let mut seen: HashSet<String> = HashSet::with_capacity(values.len());
    for v in values {
        let email = py_trim(&v).to_lowercase();
        if !email.is_empty() && seen.insert(email.clone()) {
            unique.push(email);
        }
    }
    Ok(unique)
}

/// `_emails_from_value`.
pub fn _emails_from_value(value: serde_json::Value) -> Result<Vec<String>, String> {
    let mut out = Vec::new();
    emails_from_value(&value, &mut out);
    Ok(out)
}

/// `_message_recipients`.
pub fn _message_recipients(msg: serde_json::Value) -> Result<Vec<String>, String> {
    message_recipients(&msg)
}

fn sender_of(map: &Map<String, Value>) -> String {
    let mut chosen: Option<&Value> = None;
    for key in ["from", "sender", "from_email", "from_address"] {
        if let Some(v) = map.get(key)
            && is_py_truthy(v)
        {
            chosen = Some(v);
            break;
        }
    }
    let Some(val) = chosen else {
        return String::new();
    };
    if let Value::Object(obj) = val {
        if let Some(Value::Object(ea)) = obj.get("emailAddress") {
            return ea.get("address").map(py_str_or_empty).unwrap_or_default();
        }
        for key in ["address", "email", "name"] {
            if let Some(v) = obj.get(key)
                && is_py_truthy(v)
            {
                return py_str_or_empty(v);
            }
        }
        return String::new();
    }
    py_str_or_empty(val)
}

fn format_unix_timestamp(raw_ts: f64) -> Option<String> {
    if !raw_ts.is_finite() {
        return None;
    }
    let mut ts = raw_ts;
    if ts > 10_000_000_000.0 {
        ts /= 1000.0;
    }
    let whole = ts.floor();
    if whole < -62_135_596_800.0 || whole > 253_402_300_799.0 {
        return None;
    }
    let secs = whole as i64;
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let (year, month, day) = civil_from_days(days);
    if !(1..=9999).contains(&year) {
        return None;
    }
    let hh = rem / 3600;
    let mm = (rem % 3600) / 60;
    let ss = rem % 60;
    Some(format!(
        "{year:04}-{month:02}-{day:02}T{hh:02}:{mm:02}:{ss:02}Z"
    ))
}

fn format_received_time(val: Option<&Value>) -> Option<String> {
    let Some(v) = val else {
        return Some(String::new());
    };
    match v {
        Value::Bool(b) => format_unix_timestamp(if *b { 1.0 } else { 0.0 }),
        Value::Number(n) => {
            let f = n.as_f64()?;
            format_unix_timestamp(f)
        }
        Value::String(s) => {
            if !s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()) {
                let f = s.parse::<f64>().ok()?;
                return format_unix_timestamp(f);
            }
            if !s.is_ascii() && s.chars().all(|c| c.is_numeric()) {
                return None;
            }
            Some(s.clone())
        }
        other => Some(py_str_or_empty(other)),
    }
}

fn take_chars(s: &str, max_chars: usize) -> String {
    match s.char_indices().nth(max_chars) {
        Some((idx, _)) => s[..idx].to_string(),
        None => s.to_string(),
    }
}

fn message_body_text(map: &Map<String, Value>) -> Result<Option<String>, String> {
    let raw_body = first_val(
        map,
        &["body", "raw_text", "text", "content", "html", "raw_html"],
    )
    .map(py_str_or_empty)
    .unwrap_or_default();
    let Some(decoded_body) = decode_rfc822_body(raw_body.clone())? else {
        return Ok(None);
    };
    if !decoded_body.is_empty() {
        return Ok(Some(decoded_body));
    }
    let displayed_body = _display_text(Value::String(raw_body))?;
    let extracted = first_val(map, &["extracted_json", "results"])
        .map(py_str_or_empty)
        .unwrap_or_default();
    let displayed_codes: HashSet<&str> = otp_re()
        .captures_iter(&displayed_body)
        .filter_map(|c| c.get(2).map(|m| m.as_str()))
        .collect();
    let extracted_codes: HashSet<&str> = otp_re()
        .captures_iter(&extracted)
        .filter_map(|c| c.get(2).map(|m| m.as_str()))
        .collect();
    if !displayed_codes.is_empty()
        && !extracted_codes.is_empty()
        && displayed_codes.iter().any(|c| extracted_codes.contains(c))
    {
        return Ok(Some(extracted));
    }
    if !displayed_codes.is_empty() {
        return Ok(Some(displayed_body));
    }
    if !extracted_codes.is_empty() {
        return Ok(Some(extracted));
    }
    let fallback_val = first_val(
        map,
        &[
            "bodyPreview",
            "preview",
            "text",
            "content",
            "body",
            "raw_text",
            "html",
            "raw_html",
            "extracted_json",
            "results",
        ],
    )
    .cloned()
    .unwrap_or_else(|| Value::String(String::new()));
    Ok(Some(_display_text(fallback_val)?))
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct NormalizedCfworkerMessage {
    pub id: String,
    pub received_datetime: String,
    pub from_address: String,
    pub subject: String,
    pub subject_needs_py_decode: bool,
    pub body_preview: String,
    pub body_content: String,
    pub recipients: Vec<String>,
}

/// Filter (optional) and normalize a batch of CFWorker messages in one pass.
/// Returns `Ok(None)` only when an exotic MIME charset or timestamp needs Python fallback.
pub fn _normalize_cfworker_messages(
    messages: &[Value],
    email: &str,
    allow_missing_recipient: bool,
    filter_mailbox: bool,
    limit: usize,
) -> Result<Option<Vec<NormalizedCfworkerMessage>>, String> {
    let target = py_trim(email).to_lowercase();
    let mut out = Vec::with_capacity(if limit > 0 {
        limit.min(messages.len())
    } else {
        messages.len()
    });
    for raw_msg in messages {
        let recipients_for_filter = message_recipients(raw_msg)?;
        if filter_mailbox {
            let matched = recipients_for_filter.iter().any(|r| r == &target)
                || (allow_missing_recipient && recipients_for_filter.is_empty());
            if !matched {
                continue;
            }
        }
        let owned_map;
        let map = match raw_msg {
            Value::Object(m) => m,
            other => {
                let mut m = Map::new();
                m.insert("body".to_string(), Value::String(py_str_or_empty(other)));
                owned_map = m;
                &owned_map
            }
        };
        let subject_raw = first_val(map, &["subject", "title"])
            .map(py_str_or_empty)
            .unwrap_or_default();
        let subject_needs_py_decode = subject_raw.contains("=?");
        let Some(mut body_text) = message_body_text(map)? else {
            return Ok(None);
        };
        if let Some(Value::Object(bmap)) = map.get("body") {
            let chosen = bmap
                .get("content")
                .filter(|v| is_py_truthy(v))
                .or_else(|| bmap.get("text").filter(|v| is_py_truthy(v)))
                .cloned()
                .unwrap_or_else(|| Value::String(body_text));
            body_text = _display_text(chosen)?;
        }
        let from_address = sender_of(map);
        let received_val = first_val(
            map,
            &[
                "receivedDateTime",
                "received_at",
                "created_at",
                "date",
                "timestamp",
            ],
        );
        let Some(received_datetime) = format_received_time(received_val) else {
            return Ok(None);
        };
        let id = first_val(map, &["id", "message_id"])
            .map(py_str_or_empty)
            .unwrap_or_default();
        let body_preview = take_chars(&body_text, 500);
        out.push(NormalizedCfworkerMessage {
            id,
            received_datetime,
            from_address,
            subject: subject_raw,
            subject_needs_py_decode,
            body_preview,
            body_content: body_text,
            recipients: recipients_for_filter,
        });
        if limit > 0 && out.len() >= limit {
            break;
        }
    }
    Ok(Some(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn display_text_strips_style_and_keeps_otp() {
        let html = "<html><head><style>.code{font-size:24px}</style></head><body><p>Your code is <strong>302959</strong></p></body></html>";
        let out = _display_text(json!(html)).unwrap();
        assert_eq!(out, "Your code is 302959");
    }

    #[test]
    fn strip_leading_css_handles_media_query() {
        let css = "#bodyCell { padding: 20px; } @media only screen { body { width: 100%; } } Hello 388302";
        let out = _strip_leading_css(json!(css)).unwrap();
        assert_eq!(out.trim(), "Hello 388302");
    }

    #[test]
    fn extract_emails_dedups_and_filters_domain() {
        let payload = json!({
            "emails": ["A@Liziai.Cloud", "b@other.com", "a@liziai.cloud"],
            "note": "contact c@liziai.cloud"
        });
        let out = _extract_emails(payload, "liziai.cloud".to_string()).unwrap();
        assert_eq!(out, vec!["a@liziai.cloud", "c@liziai.cloud"]);
    }

    #[test]
    fn normalizes_and_filters_cfworker_messages() {
        let msgs = vec![
            json!({
                "id": "m1",
                "to_address": "other@liziai.cloud",
                "subject": "Ignore me",
                "body": "code 111111"
            }),
            json!({
                "id": "m2",
                "to_address": "Alice@liziai.cloud",
                "from": {"emailAddress": {"address": "noreply@openai.com"}},
                "subject": "ChatGPT code",
                "html": "<p>Your code is <b>482917</b></p>",
                "timestamp": 1_712_000_000_000i64
            }),
        ];
        let out = _normalize_cfworker_messages(&msgs, "alice@liziai.cloud", false, true, 10)
            .expect("ok")
            .expect("some");
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].id, "m2");
        assert_eq!(out[0].from_address, "noreply@openai.com");
        assert_eq!(out[0].received_datetime, "2024-04-01T19:33:20Z");
        assert!(out[0].body_content.contains("482917"));
    }
}
