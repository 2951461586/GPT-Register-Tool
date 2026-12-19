//! Rust port of the hot OTP extraction and fake-context filtering loops
//! from `sms_tool/mailbox/mail_otp.py`.
//!
//! Eliminates per-candidate dynamic regex compilation (which thrashed CPython's
//! 512-entry `re._cache`) while preserving exact character-window and scoring
//! semantics.

#![forbid(unsafe_code)]

use std::borrow::Cow;
use std::collections::HashSet;
use std::sync::OnceLock;

use regex::Regex;
use serde_json::{Map, Value};
use sms_py_common::pytext::py_trim;

const OPENAI_OTP_SENDER_MARKERS: &[&str] = &[
    "openai.com",
    "chatgpt.com",
    "auth.openai",
    "tm.openai",
    "tm.open",
];

const BAD_OTP_SENDER_MARKERS: &[&str] = &["tm1.openai.com", "tm1.openai"];

const OTP_CONTEXT_MARKERS: &[&str] = &[
    "code",
    "verification",
    "verify",
    "openai",
    "chatgpt",
    "login",
    "验证码",
    "驗證碼",
];

const SECONDARY_CONTEXT_MARKERS: &[&str] = &["your", "is", "use", "enter", "sign"];

const FAKE_OTP_CONTEXT_MARKERS: &[&str] = &[
    "tracking",
    "track id",
    "message id",
    "ticket",
    "utm",
    "unsubscribe",
    "pixel",
    "color",
    "background",
    "border",
    "font-size",
    "padding",
    "margin",
    "radius",
    "hex",
    "rgb",
    "rgba",
    "received",
    "arc-",
    "dkim",
    "spf",
    "content-type",
    "mime",
    "boundary",
    "for <",
    "m=+",
    "timestamp",
    "message-id",
];

const CSS_COLOR_KEYWORDS: &[&str] = &["color", "background", "border", "rgb", "rgba", "font"];
const CSS_UNITS: &[&str] = &["px", "em", "rem", "%"];

struct CompiledRegexes {
    html_strip: Regex,
    otp: Regex,
    email_around: Regex,
    email_addr: Regex,
    tm1_bounce: Regex,
}

fn regexes() -> Result<&'static CompiledRegexes, String> {
    static CACHE: OnceLock<Result<CompiledRegexes, String>> = OnceLock::new();
    CACHE
        .get_or_init(|| {
            Ok(CompiledRegexes {
                html_strip: Regex::new(
                    r"(?is)<!--.*?-->|<(?:style|script)\b[^>]*>.*?</(?:style|script)>",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                otp: Regex::new(r"(^|[^0-9])([0-9]{6})([^0-9]|$)")
                    .map_err(|e| format!("ValueError: {e}"))?,
                email_around: Regex::new(r"(?i)[a-z0-9._%+-]\.?\d{6}@|@.*\d{6}[a-z0-9._-]")
                    .map_err(|e| format!("ValueError: {e}"))?,
                email_addr: Regex::new(r"(?i)[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}")
                    .map_err(|e| format!("ValueError: {e}"))?,
                tm1_bounce: Regex::new(r"\bbounces?\+[^\s@]+@tm1\.openai\.com\b")
                    .map_err(|e| format!("ValueError: {e}"))?,
            })
        })
        .as_ref()
        .map_err(Clone::clone)
}

#[inline]
fn is_py_whitespace(ch: char) -> bool {
    ch.is_whitespace() || matches!(ch, '\x1c'..='\x1f')
}

#[inline]
fn is_py_word_char(ch: char) -> bool {
    ch == '_' || ch.is_alphanumeric()
}

fn has_any(haystack: &str, needles: &[&str]) -> bool {
    needles.iter().any(|n| haystack.contains(n))
}

fn left_n_chars(s: &str, byte_pos: usize, n: usize) -> usize {
    if s.is_ascii() {
        return byte_pos.saturating_sub(n);
    }
    let mut start = byte_pos;
    for _ in 0..n {
        let Some(ch) = s[..start].chars().next_back() else {
            break;
        };
        start -= ch.len_utf8();
    }
    start
}

fn right_n_chars(s: &str, byte_pos: usize, n: usize) -> usize {
    if s.is_ascii() {
        return (byte_pos + n).min(s.len());
    }
    let mut end = byte_pos;
    for _ in 0..n {
        let Some(ch) = s[end..].chars().next() else {
            break;
        };
        end += ch.len_utf8();
    }
    end
}

fn ends_with_ascii_ci(s: &str, kw: &str) -> bool {
    s.len() >= kw.len()
        && s.is_char_boundary(s.len() - kw.len())
        && s[s.len() - kw.len()..].eq_ignore_ascii_case(kw)
}

/// Exact non-compiling equivalent of:
/// `re.search(r"(?i)(color|background|border|rgb|rgba|font)[^\n]{0,20}#?" + code, context)`
fn matches_css_color_context(context: &str, code: &str) -> bool {
    let bytes = context.as_bytes();
    let mut search_from = 0usize;
    while let Some(rel) = context[search_from..].find(code) {
        let p = search_from + rel;
        let anchors = if p > 0 && bytes[p - 1] == b'#' {
            [Some(p), Some(p - 1)]
        } else {
            [Some(p), None]
        };
        for anchor in anchors.into_iter().flatten() {
            let mut cur = anchor;
            for step in 0..=20 {
                if CSS_COLOR_KEYWORDS
                    .iter()
                    .any(|kw| ends_with_ascii_ci(&context[..cur], kw))
                {
                    return true;
                }
                if step == 20 {
                    break;
                }
                let Some(ch) = context[..cur].chars().next_back() else {
                    break;
                };
                if ch == '\n' {
                    break;
                }
                cur -= ch.len_utf8();
            }
        }
        search_from = p + 1;
    }
    false
}

/// Exact non-compiling equivalent of:
/// `re.search(r"(?i)" + code + r"\s*(px|em|rem|%)\b", context)`
fn matches_css_unit_context(context: &str, code: &str) -> bool {
    let mut search_from = 0usize;
    while let Some(rel) = context[search_from..].find(code) {
        let p = search_from + rel;
        let mut q = p + code.len();
        for ch in context[q..].chars() {
            if is_py_whitespace(ch) {
                q += ch.len_utf8();
            } else {
                break;
            }
        }
        let rest = &context[q..];
        for unit in CSS_UNITS {
            if rest.len() >= unit.len()
                && rest.is_char_boundary(unit.len())
                && rest[..unit.len()].eq_ignore_ascii_case(unit)
            {
                let next_is_word = rest[unit.len()..]
                    .chars()
                    .next()
                    .is_some_and(is_py_word_char);
                let boundary_ok = if *unit == "%" {
                    next_is_word
                } else {
                    !next_is_word
                };
                if boundary_ok {
                    return true;
                }
            }
        }
        search_from = p + 1;
    }
    false
}

pub(crate) fn looks_fake_lowered(lowered: &str) -> bool {
    if has_any(lowered, OTP_CONTEXT_MARKERS) {
        return false;
    }
    has_any(lowered, FAKE_OTP_CONTEXT_MARKERS)
}

pub(crate) fn extract_str(input: &str) -> Result<String, String> {
    if input.is_empty() {
        return Ok(String::new());
    }
    let rx = regexes()?;
    let text: Cow<'_, str> = if input.contains('<') {
        rx.html_strip.replace_all(input, " ")
    } else {
        Cow::Borrowed(input)
    };

    let mut best_score = -1i32;
    let mut best_code: Option<&str> = None;

    for caps in rx.otp.captures_iter(&text) {
        let Some(m) = caps.get(2) else {
            continue;
        };
        let code = m.as_str();
        let (start, end) = (m.start(), m.end());

        let around = &text[left_n_chars(&text, start, 3)..right_n_chars(&text, end, 3)];
        if rx.email_around.is_match(around) {
            continue;
        }
        let char_before = text[..start].chars().next_back();
        let char_after = text[end..].chars().next();
        if char_before.is_some_and(|c| matches!(c, 'a'..='f' | 'A'..='F' | '0'..='9' | '-')) {
            continue;
        }
        if char_after.is_some_and(|c| matches!(c, 'a'..='f' | 'A'..='F' | '0'..='9' | '-')) {
            continue;
        }
        if char_before == Some('#') {
            continue;
        }

        let before = &text[left_n_chars(&text, start, 2)..start];
        let after = &text[end..right_n_chars(&text, end, 2)];
        let context = &text[left_n_chars(&text, start, 80)..right_n_chars(&text, end, 80)];
        let context_lc = context.to_lowercase();
        let before_lc = text[left_n_chars(&text, start, 60)..start].to_lowercase();

        if has_any(&before_lc, FAKE_OTP_CONTEXT_MARKERS)
            && !has_any(&before_lc, OTP_CONTEXT_MARKERS)
        {
            continue;
        }
        if looks_fake_lowered(&context_lc) {
            continue;
        }
        if matches_css_color_context(context, code) || matches_css_unit_context(context, code) {
            continue;
        }

        let mut score = 0i32;
        if has_any(&context_lc, OTP_CONTEXT_MARKERS) {
            score += 10;
        }
        if has_any(&context_lc, SECONDARY_CONTEXT_MARKERS) {
            score += 2;
        }
        if before.chars().any(|c| !is_py_whitespace(c))
            || after.chars().any(|c| !is_py_whitespace(c))
        {
            score += 1;
        }
        if score > best_score {
            best_score = score;
            best_code = Some(code);
        }
    }
    Ok(best_code.map(str::to_string).unwrap_or_default())
}

fn value_to_lower_str(value: Value) -> String {
    match value {
        Value::String(s) => s.to_lowercase(),
        Value::Null | Value::Bool(false) => String::new(),
        Value::Bool(true) => "true".to_string(),
        Value::Number(n)
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) =>
        {
            String::new()
        }
        Value::Number(n) => n.to_string().to_lowercase(),
        Value::Array(ref a) if a.is_empty() => String::new(),
        Value::Object(ref m) if m.is_empty() => String::new(),
        other => other.to_string().to_lowercase(),
    }
}

/// Port of `_extract_otp_from_text` (`sms_tool/mailbox/mail_otp.py:46`).
pub fn _extract_otp_from_text(text: serde_json::Value) -> Result<String, String> {
    match text {
        Value::String(s) => extract_str(&s),
        Value::Null | Value::Bool(false) => Ok(String::new()),
        Value::Number(n)
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) =>
        {
            Ok(String::new())
        }
        Value::Array(ref a) if a.is_empty() => Ok(String::new()),
        Value::Object(ref m) if m.is_empty() => Ok(String::new()),
        _ => Err("TypeError: expected string".to_string()),
    }
}

/// Port of `_looks_fake_otp_context` (`sms_tool/mailbox/mail_otp.py:195`).
pub fn _looks_fake_otp_context(lowered_text: serde_json::Value) -> Result<bool, String> {
    Ok(looks_fake_lowered(&value_to_lower_str(lowered_text)))
}

/// Port of `_message_looks_fake_otp_noise` (`sms_tool/mailbox/mail_otp.py:202`).
pub fn _message_looks_fake_otp_noise(text: serde_json::Value) -> Result<bool, String> {
    Ok(looks_fake_lowered(&value_to_lower_str(text)))
}

// ---------------------------------------------------------------------------
// Shared Gregorian civil-date & ISO-8601 datetime helpers + batch OTP picker
// ---------------------------------------------------------------------------

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ParsedDateTime {
    pub year: i32,
    pub month: u32,
    pub day: u32,
    pub hour: u32,
    pub minute: u32,
    pub second: u32,
    pub microsecond: u32,
    /// Offset from UTC in seconds, or `None` when timezone-naive.
    pub tz_offset_secs: Option<i32>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ResolvedTs {
    Aware(i64),
    Naive(ParsedDateTime),
    Invalid,
}

pub(crate) fn is_leap_year(y: i32) -> bool {
    (y % 4 == 0 && y % 100 != 0) || (y % 400 == 0)
}

pub(crate) fn days_in_month(y: i32, m: u32) -> u32 {
    match m {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => {
            if is_leap_year(y) {
                29
            } else {
                28
            }
        }
        _ => 0,
    }
}

pub(crate) fn days_from_civil(y: i32, m: u32, d: u32) -> i64 {
    let y = i64::from(y) - if m <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = (y - era * 400) as u64;
    let m64 = u64::from(m);
    let d64 = u64::from(d);
    let doy = (153 * (if m64 > 2 { m64 - 3 } else { m64 + 9 }) + 2) / 5 + d64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe as i64 - 719_468
}

pub(crate) fn civil_from_days(z: i64) -> (i32, u32, u32) {
    let z = z + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = y + if m <= 2 { 1 } else { 0 };
    (y as i32, m as u32, d as u32)
}

fn parse_ascii_u32(bytes: &[u8]) -> Option<u32> {
    if bytes.is_empty() || !bytes.iter().all(u8::is_ascii_digit) {
        return None;
    }
    let mut acc: u32 = 0;
    for &b in bytes {
        acc = acc.checked_mul(10)?.checked_add(u32::from(b - b'0'))?;
    }
    Some(acc)
}

impl ParsedDateTime {
    pub(crate) fn format_iso(&self) -> String {
        use std::fmt::Write;
        let mut out = String::with_capacity(32);
        let _ = write!(
            out,
            "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}",
            self.year, self.month, self.day, self.hour, self.minute, self.second
        );
        if self.microsecond > 0 {
            let _ = write!(out, ".{:06}", self.microsecond);
        }
        if let Some(offset) = self.tz_offset_secs {
            let sign = if offset < 0 { '-' } else { '+' };
            let abs = offset.unsigned_abs();
            let hh = abs / 3600;
            let mm = (abs % 3600) / 60;
            let ss = abs % 60;
            let _ = write!(out, "{sign}{hh:02}:{mm:02}");
            if ss > 0 {
                let _ = write!(out, ":{ss:02}");
            }
        }
        out
    }

    pub(crate) fn aware_unix_int(&self) -> Option<i64> {
        let offset = self.tz_offset_secs?;
        let days = days_from_civil(self.year, self.month, self.day);
        let secs = days * 86_400
            + i64::from(self.hour) * 3600
            + i64::from(self.minute) * 60
            + i64::from(self.second)
            - i64::from(offset);
        let ts = secs as f64 + f64::from(self.microsecond) / 1_000_000.0;
        Some(ts as i64)
    }
}

/// Match Python 3.11+ `datetime.fromisoformat(value.replace("Z", "+00:00"))`.
pub(crate) fn parse_iso_datetime(raw: &str) -> Option<ParsedDateTime> {
    if raw.is_empty() || !raw.is_ascii() {
        return None;
    }
    let replaced = if raw.contains('Z') {
        Cow::Owned(raw.replace('Z', "+00:00"))
    } else {
        Cow::Borrowed(raw)
    };
    let s = replaced.as_ref();
    let b = s.as_bytes();
    if b.len() < 10 || b[4] != b'-' || b[7] != b'-' {
        return None;
    }
    let year = parse_ascii_u32(&b[0..4])? as i32;
    let month = parse_ascii_u32(&b[5..7])?;
    let day = parse_ascii_u32(&b[8..10])?;
    if !(1..=9999).contains(&year)
        || !(1..=12).contains(&month)
        || day < 1
        || day > days_in_month(year, month)
    {
        return None;
    }
    if b.len() == 10 {
        return Some(ParsedDateTime {
            year,
            month,
            day,
            hour: 0,
            minute: 0,
            second: 0,
            microsecond: 0,
            tz_offset_secs: None,
        });
    }
    // Single ASCII separator between date and time (Python allows any 1-char sep such as 'T', ' ', 't')
    let rest = &b[11..];
    if rest.len() < 5 || rest[2] != b':' {
        return None;
    }
    let hour = parse_ascii_u32(&rest[0..2])?;
    let minute = parse_ascii_u32(&rest[3..5])?;
    if hour > 23 || minute > 59 {
        return None;
    }
    let mut pos = 5usize;
    let mut second = 0u32;
    let mut microsecond = 0u32;
    if pos < rest.len() && rest[pos] == b':' {
        if pos + 3 > rest.len() {
            return None;
        }
        second = parse_ascii_u32(&rest[pos + 1..pos + 3])?;
        if second > 59 {
            return None;
        }
        pos += 3;
        if pos < rest.len() && (rest[pos] == b'.' || rest[pos] == b',') {
            pos += 1;
            let frac_start = pos;
            while pos < rest.len() && rest[pos].is_ascii_digit() {
                pos += 1;
            }
            let frac_len = pos - frac_start;
            if frac_len == 0 {
                return None;
            }
            let mut us: u32 = 0;
            for i in 0..6 {
                let digit = if i < frac_len {
                    u32::from(rest[frac_start + i] - b'0')
                } else {
                    0
                };
                us = us * 10 + digit;
            }
            microsecond = us;
        }
    }
    let tz_offset_secs = if pos == rest.len() {
        None
    } else {
        let tz = &rest[pos..];
        if tz == b"z" || tz == b"Z" {
            Some(0)
        } else {
            let sign: i32 = match tz[0] {
                b'+' => 1,
                b'-' => -1,
                _ => return None,
            };
            let t = &tz[1..];
            let (oh, om, os) = match t.len() {
                2 => (parse_ascii_u32(t)?, 0, 0),
                4 => (parse_ascii_u32(&t[0..2])?, parse_ascii_u32(&t[2..4])?, 0),
                5 if t[2] == b':' => (parse_ascii_u32(&t[0..2])?, parse_ascii_u32(&t[3..5])?, 0),
                6 => (
                    parse_ascii_u32(&t[0..2])?,
                    parse_ascii_u32(&t[2..4])?,
                    parse_ascii_u32(&t[4..6])?,
                ),
                8 if t[2] == b':' && t[5] == b':' => (
                    parse_ascii_u32(&t[0..2])?,
                    parse_ascii_u32(&t[3..5])?,
                    parse_ascii_u32(&t[6..8])?,
                ),
                _ => return None,
            };
            if oh > 23 || om > 59 || os > 59 {
                return None;
            }
            let total = (oh * 3600 + om * 60 + os) as i32;
            if total >= 86_400 {
                return None;
            }
            Some(sign * total)
        }
    };
    Some(ParsedDateTime {
        year,
        month,
        day,
        hour,
        minute,
        second,
        microsecond,
        tz_offset_secs,
    })
}

pub(crate) fn resolve_iso_ts(raw: &str) -> ResolvedTs {
    let Some(dt) = parse_iso_datetime(raw) else {
        return ResolvedTs::Invalid;
    };
    match dt.aware_unix_int() {
        Some(ts) => ResolvedTs::Aware(ts),
        None => ResolvedTs::Naive(dt),
    }
}

fn py_str_repr(s: &str, out: &mut String) {
    let use_double = s.contains('\'') && !s.contains('"');
    let quote = if use_double { '"' } else { '\'' };
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\'' if !use_double => out.push_str("\\'"),
            '"' if use_double => out.push_str("\\\""),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 || c as u32 == 0x7f => {
                use std::fmt::Write;
                let _ = write!(out, "\\x{:02x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out.push(quote);
}

fn py_repr_into(value: &Value, out: &mut String) {
    match value {
        Value::Null => out.push_str("None"),
        Value::Bool(true) => out.push_str("True"),
        Value::Bool(false) => out.push_str("False"),
        Value::Number(n) => out.push_str(&n.to_string()),
        Value::String(s) => py_str_repr(s, out),
        Value::Array(arr) => {
            out.push('[');
            for (idx, item) in arr.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                py_repr_into(item, out);
            }
            out.push(']');
        }
        Value::Object(obj) => {
            out.push('{');
            for (idx, (k, v)) in obj.iter().enumerate() {
                if idx > 0 {
                    out.push_str(", ");
                }
                py_str_repr(k, out);
                out.push_str(": ");
                py_repr_into(v, out);
            }
            out.push('}');
        }
    }
}

fn py_str_or_empty(value: &Value) -> String {
    match value {
        Value::Null | Value::Bool(false) => String::new(),
        Value::Bool(true) => "True".to_string(),
        Value::Number(n) => {
            if n.as_i64() == Some(0) || n.as_u64() == Some(0) || n.as_f64() == Some(0.0) {
                String::new()
            } else {
                n.to_string()
            }
        }
        Value::String(s) => s.clone(),
        Value::Array(arr) if arr.is_empty() => String::new(),
        Value::Object(obj) if obj.is_empty() => String::new(),
        other => {
            let mut out = String::new();
            py_repr_into(other, &mut out);
            out
        }
    }
}

fn msg_id_of(map: &Map<String, Value>) -> String {
    let raw = map
        .get("id")
        .map(py_str_or_empty)
        .filter(|s| !s.is_empty())
        .or_else(|| map.get("message_id").map(py_str_or_empty))
        .unwrap_or_default();
    py_trim(&raw).to_string()
}

fn message_sender(map: &Map<String, Value>) -> String {
    let mut values: Vec<String> = Vec::with_capacity(4);
    values.push(map.get("from").map(py_str_or_empty).unwrap_or_default());
    if let Some(Value::Object(sender)) = map.get("sender") {
        let addr = sender
            .get("emailAddress")
            .and_then(|v| v.as_object())
            .and_then(|ea| ea.get("address"))
            .map(py_str_or_empty)
            .unwrap_or_default();
        values.push(addr);
    }
    if let Some(Value::Array(headers)) = map.get("internetMessageHeaders") {
        for hdr in headers {
            if let Value::Object(hmap) = hdr {
                let name = py_trim(&hmap.get("name").map(py_str_or_empty).unwrap_or_default())
                    .to_lowercase();
                if matches!(
                    name.as_str(),
                    "from" | "sender" | "return-path" | "reply-to"
                ) {
                    values.push(hmap.get("value").map(py_str_or_empty).unwrap_or_default());
                }
            }
        }
    }
    values.join(" ").to_lowercase()
}

fn bad_otp_sender(sender_lc: &str, rx: &CompiledRegexes) -> bool {
    if rx.tm1_bounce.is_match(sender_lc) {
        return false;
    }
    BAD_OTP_SENDER_MARKERS.iter().any(|m| sender_lc.contains(m))
}

fn allowed_otp_sender(sender_lc: &str) -> bool {
    OPENAI_OTP_SENDER_MARKERS
        .iter()
        .any(|m| sender_lc.contains(m))
}

fn canonical_mailbox_email(value: &str) -> String {
    let text = py_trim(value).to_lowercase();
    let Some((local, domain)) = text.rsplit_once('@') else {
        return String::new();
    };
    if local.is_empty() || domain.is_empty() {
        return String::new();
    }
    format!("{local}@{domain}")
}

fn message_recipients(map: &Map<String, Value>, rx: &CompiledRegexes) -> Vec<String> {
    let mut recipients: Vec<String> = Vec::new();
    for key in ["toRecipients", "ccRecipients", "bccRecipients"] {
        if let Some(Value::Array(items)) = map.get(key) {
            for item in items {
                if let Value::Object(imap) = item
                    && let Some(Value::Object(ea)) = imap.get("emailAddress")
                    && let Some(addr_val) = ea.get("address")
                {
                    let addr = py_trim(&py_str_or_empty(addr_val)).to_lowercase();
                    if !addr.is_empty() {
                        recipients.push(addr);
                    }
                }
            }
        }
    }
    if let Some(Value::Array(headers)) = map.get("internetMessageHeaders") {
        for hdr in headers {
            if let Value::Object(hmap) = hdr {
                let name = py_trim(&hmap.get("name").map(py_str_or_empty).unwrap_or_default())
                    .to_lowercase();
                if matches!(
                    name.as_str(),
                    "to" | "cc" | "bcc" | "delivered-to" | "x-original-to" | "x-forwarded-to"
                ) {
                    let val = hmap.get("value").map(py_str_or_empty).unwrap_or_default();
                    for m in rx.email_addr.find_iter(&val) {
                        recipients.push(m.as_str().to_ascii_lowercase());
                    }
                }
            }
        }
    }
    recipients
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OtpCandidate {
    pub otp: String,
    pub id: String,
    pub received_ts: i64,
}

#[derive(Debug)]
pub enum PickOtpError {
    NeedNaiveFallback,
    Message(String),
}

/// Batched single-pass OTP candidate selector matching
/// `sms_tool/mailbox/mail_otp.py::pick_latest_otp_candidate` &
/// `sms_tool/mailbox/router.py::latest_email_otp_candidate`.
pub fn pick_latest_otp_candidate_with_resolver<F>(
    messages: &[Value],
    mailbox_email: &str,
    requires_sender_filter: bool,
    keyword: &str,
    issued_after_unix: i64,
    seen_message_ids: &HashSet<String>,
    seen_message_received_ts: i64,
    excluded_otps: &HashSet<String>,
    mut resolve_naive: F,
) -> Result<Option<OtpCandidate>, PickOtpError>
where
    F: FnMut(ParsedDateTime) -> Result<i64, PickOtpError>,
{
    let rx = regexes().map_err(PickOtpError::Message)?;
    let keywords: Vec<String> = keyword
        .split('|')
        .map(|p| py_trim(p).to_lowercase())
        .filter(|p| !p.is_empty())
        .collect();
    let mailbox_key = canonical_mailbox_email(mailbox_email);
    let mut latest: Option<OtpCandidate> = None;

    for msg in messages {
        let empty = Map::new();
        let map = match msg {
            Value::Object(m) => m,
            Value::Null => &empty,
            _ => continue,
        };
        let id = msg_id_of(map);
        if !seen_message_ids.is_empty() && seen_message_ids.contains(&id) {
            continue;
        }
        let raw_dt = map
            .get("receivedDateTime")
            .map(py_str_or_empty)
            .unwrap_or_default();
        let mut cached_ts: Option<i64> = None;
        let get_ts = |cached: &mut Option<i64>, resolver: &mut F| -> Result<i64, PickOtpError> {
            if let Some(v) = *cached {
                return Ok(v);
            }
            let ts = if raw_dt.is_empty() {
                0
            } else {
                match resolve_iso_ts(&raw_dt) {
                    ResolvedTs::Aware(v) => v,
                    ResolvedTs::Naive(dt) => resolver(dt)?,
                    ResolvedTs::Invalid => 0,
                }
            };
            *cached = Some(ts);
            Ok(ts)
        };

        if issued_after_unix > 0 {
            let recv_ts = get_ts(&mut cached_ts, &mut resolve_naive)?;
            if recv_ts != 0 && recv_ts < issued_after_unix {
                continue;
            }
        }
        let subject = map.get("subject").map(py_str_or_empty).unwrap_or_default();
        let sender = message_sender(map);
        if bad_otp_sender(&sender, rx) {
            continue;
        }
        if requires_sender_filter && rx.email_addr.is_match(&sender) && !allowed_otp_sender(&sender)
        {
            continue;
        }
        if !keywords.is_empty() {
            let subject_lc = subject.to_lowercase();
            if !keywords.iter().any(|k| subject_lc.contains(k.as_str())) {
                continue;
            }
        }
        let recipients = message_recipients(map, rx);
        if !recipients.is_empty()
            && (mailbox_key.is_empty()
                || !recipients
                    .iter()
                    .any(|r| canonical_mailbox_email(r) == mailbox_key))
        {
            continue;
        }
        let preview = map
            .get("bodyPreview")
            .map(py_str_or_empty)
            .unwrap_or_default();
        let content = map
            .get("body")
            .and_then(|b| b.as_object())
            .and_then(|o| o.get("content"))
            .map(py_str_or_empty)
            .unwrap_or_default();
        let mut body = String::with_capacity(subject.len() + preview.len() + content.len() + 2);
        body.push_str(&subject);
        body.push('\n');
        body.push_str(&preview);
        body.push('\n');
        body.push_str(&content);
        if looks_fake_lowered(&body.to_lowercase()) {
            continue;
        }
        let otp = extract_str(&body).map_err(PickOtpError::Message)?;
        if otp.is_empty() || excluded_otps.contains(&otp) {
            continue;
        }
        let recv_ts = get_ts(&mut cached_ts, &mut resolve_naive)?;
        if seen_message_received_ts != 0 && recv_ts != 0 && recv_ts < seen_message_received_ts {
            continue;
        }
        let candidate = OtpCandidate {
            otp,
            id,
            received_ts: recv_ts,
        };
        match &latest {
            None => latest = Some(candidate),
            Some(cur) => {
                if candidate.received_ts != 0 && cur.received_ts != 0 {
                    if candidate.received_ts > cur.received_ts {
                        latest = Some(candidate);
                    }
                } else if cur.received_ts == 0 {
                    latest = Some(candidate);
                }
            }
        }
    }
    Ok(latest)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn extracts_real_otp_and_rejects_css_hex_and_tracking_noise() {
        let html = r#"<style>.a{color:#123456;font-size:14px}</style><!-- tracking 998877 -->
        Hello user123456@example.com, your ChatGPT verification code is <b>482917</b>.
        <span style="color:#334455">margin 112233px tracking 776655</span>"#;
        assert_eq!(_extract_otp_from_text(json!(html)).expect("otp"), "482917");
        assert_eq!(
            _extract_otp_from_text(json!(r#"{"value":"453831","remark":"ChatGPT OTP"}"#))
                .expect("cfworker"),
            "453831"
        );
        assert_eq!(
            _extract_otp_from_text(json!("您的 OpenAI 验证码是 738291")).expect("zh"),
            "738291"
        );
        assert_eq!(
            _extract_otp_from_text(json!("width: 123456px; code 654321")).expect("px"),
            "654321"
        );
        assert!(_looks_fake_otp_context(json!("tracking id 123456")).expect("fake"));
        assert!(
            !_looks_fake_otp_context(json!("tracking id; verification code 123456")).expect("ok")
        );
    }

    #[test]
    fn picks_latest_otp_candidate_filtering_sender_recipient_seen_and_time() {
        let msgs = vec![
            json!({
                "id": "m-old",
                "subject": "Your ChatGPT login code",
                "from": "OpenAI <noreply@openai.com>",
                "receivedDateTime": "2026-04-01T10:00:00Z",
                "bodyPreview": "Your code is 111222",
                "toRecipients": [{"emailAddress": {"address": "user@gmail.com"}}]
            }),
            json!({
                "id": "m-bad-sender",
                "subject": "Your ChatGPT login code",
                "from": "noreply@tm1.openai.com",
                "receivedDateTime": "2026-04-01T10:05:00Z",
                "bodyPreview": "Your code is 333444",
                "toRecipients": [{"emailAddress": {"address": "user@gmail.com"}}]
            }),
            json!({
                "id": "m-new",
                "subject": "Your ChatGPT verification code",
                "from": "bounces+123@tm1.openai.com",
                "receivedDateTime": "2026-04-01T10:02:00Z",
                "body": {"content": "Enter verification code 556677"},
                "toRecipients": [{"emailAddress": {"address": "USER@gmail.com"}}]
            }),
        ];
        let mut seen = HashSet::new();
        seen.insert("m-seen".to_string());
        let picked = pick_latest_otp_candidate_with_resolver(
            &msgs,
            "user@gmail.com",
            true,
            "verification code|login code",
            1_775_037_600,
            &seen,
            0,
            &HashSet::new(),
            |_| Err(PickOtpError::NeedNaiveFallback),
        )
        .expect("ok")
        .expect("candidate");
        assert_eq!(picked.id, "m-new");
        assert_eq!(picked.otp, "556677");
        assert_eq!(picked.received_ts, 1_775_037_720);
    }
}
