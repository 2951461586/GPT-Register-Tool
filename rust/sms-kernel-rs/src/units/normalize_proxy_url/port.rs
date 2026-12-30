//! Rust port of the hot proxy parsing, normalization, redaction, session-key
//! stripping, and exit-country inference functions in `sms_tool/proxy/entry.py`.

#![forbid(unsafe_code)]

use std::collections::HashSet;
use std::sync::OnceLock;

use fancy_regex::Regex as FancyRegex;
use regex::Regex;
use sha2::{Digest, Sha256};
pub(crate) use sms_py_common::proxy::{
    SplitUrl, normalize_proxy_str as normalize_str, parse_proxy_checked, parse_proxy_internal,
    proxy_to_url_internal, py_urlsplit, py_urlsplit_parts, unsplit_url,
};
use sms_py_common::pytext::{percent_decode, percent_encode, py_trim};

const USER_SID_PREFIXES: &[&str] = &[
    "-sid-",
    "_sid_",
    "-sess-",
    "_sess_",
    "-sessid-",
    "_sessid_",
    "-session-",
    "_session_",
];
const PW_SID_PREFIXES: &[&str] = &[
    "-sid-",
    "_sid_",
    "-sess-",
    "_sess_",
    "-sessid-",
    "_sessid_",
    "-session-",
    "_session_",
    "_session-",
];

struct CompiledRegexes {
    kookeey_pw: Regex,
    infer_user_region: Regex,
    ipwo_custom_zone: Regex,
    infer_kookeey_pw: Regex,
    infer_user_tail: Regex,
    user_region_retarget: Regex,
    ipwo_retarget: Regex,
    pw_region_retarget: Regex,
    redact_url_auth: Regex,
    redact_host_port_auth: Regex,
    mask_1: Regex,
    mask_2: Regex,
    mask_3: FancyRegex,
    mask_4: FancyRegex,
    mask_5: FancyRegex,
}

fn regexes() -> Result<&'static CompiledRegexes, String> {
    static CACHE: OnceLock<Result<CompiledRegexes, String>> = OnceLock::new();
    CACHE
        .get_or_init(|| {
            Ok(CompiledRegexes {
                kookeey_pw: Regex::new(
                    r"\A(?P<base>.+?)-(?P<cc>[A-Za-z]{2})-(?P<sid>[A-Za-z0-9]+)-(?P<ttl>\d+[smhd])\n?\z",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                infer_user_region: Regex::new(r"(?:region|geo|country|cc)-([A-Za-z]{2})(?:[-_:]|\n?\z)")
                    .map_err(|e| format!("ValueError: {e}"))?,
                ipwo_custom_zone: Regex::new(
                    r"(?i)(?:^|[_-])custom[_-]zone[_-]([A-Za-z]{2})(?:[_-]|\n?\z)",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                infer_kookeey_pw: Regex::new(r"\A.+?-([A-Za-z]{2})-[A-Za-z0-9]+-\d+[smhd]\n?\z")
                    .map_err(|e| format!("ValueError: {e}"))?,
                infer_user_tail: Regex::new(r"-([A-Za-z]{2})(?:-[A-Za-z0-9]+)?\n?\z")
                    .map_err(|e| format!("ValueError: {e}"))?,
                user_region_retarget: Regex::new(
                    r"(?P<lead>\A|[-_])(?P<tag>region|geo|country)(?P<sep>[-_])[A-Za-z]{2}(?P<tail>[-_]|\n?\z)",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                ipwo_retarget: Regex::new(
                    r"(?i)(?P<prefix>(?:\A|[_-])custom[_-]zone[_-])(?P<cc>[A-Za-z]{2})(?P<tail>[_-]|\n?\z)",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                pw_region_retarget: Regex::new(
                    r"(?i)(?P<prefix>(?:\A|[-_])(?:country|region|geo)[-_])(?P<cc>[A-Za-z]{2})(?P<tail>[-_]|\n?\z)",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                redact_url_auth: Regex::new(r"(?i)\b((?:https?|socks5h?)://)[^/\s\x1c-\x1f]*@")
                    .map_err(|e| format!("ValueError: {e}"))?,
                redact_host_port_auth: Regex::new(
                    r#"(?i)\b([a-z0-9.\-]+:\d+):[^\s\x1c-\x1f'"]+:[^\s\x1c-\x1f'"]+"#,
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                mask_1: Regex::new(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s\x1c-\x1f]+@")
                    .map_err(|e| format!("ValueError: {e}"))?,
                mask_2: Regex::new(
                    r#"(?i)([a-z][a-z0-9+.-]*://(?:\[[^\]]+\]|[^\s\x1c-\x1f:@/]+):\d{1,5}):[^\s\x1c-\x1f@/'"]+:[^\s\x1c-\x1f/'"]+"#,
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                mask_3: FancyRegex::new(
                    r"(?<![\w:/@.*-])[^\s\x1c-\x1f:@/\\]+:[^\s\x1c-\x1f@/\\]+@(?=(?:\[[^\]]+\]|[^\s\x1c-\x1f@/\\]+):\d{1,5})",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                mask_4: FancyRegex::new(
                    r#"(?i)(?<![\w.:/-])((?:\[[^\]]+\]|[^\s\x1c-\x1f:@/]+):\d{1,5}):[^\s\x1c-\x1f:@/'"]+:[^\s\x1c-\x1f/'"]+"#,
                )
                .map_err(|e| format!("ValueError: {e}"))?,
                mask_5: FancyRegex::new(
                    r"(?i)(?<![\w.:/-])([^\s\x1c-\x1f:@/\\]+):([^\s\x1c-\x1f:@/\\]+):((?:\[[^\]]+\]|[^\s\x1c-\x1f:@/\\]+):\d{1,5})",
                )
                .map_err(|e| format!("ValueError: {e}"))?,
            })
        })
        .as_ref()
        .map_err(Clone::clone)
}

fn rebuild_credentials(
    parsed: &SplitUrl,
    username: &str,
    password: &str,
    original: &str,
) -> String {
    if parsed.hostname.is_empty() {
        return original.to_string();
    }
    let mut host = if parsed.hostname.contains(':') && !parsed.hostname.starts_with('[') {
        format!("[{}]", parsed.hostname)
    } else {
        parsed.hostname.clone()
    };
    if let Some(p) = parsed.port
        && p != 0
    {
        host.push(':');
        host.push_str(&p.to_string());
    }
    if !username.is_empty() {
        let mut auth = percent_encode(username);
        if !password.is_empty() {
            auth.push(':');
            auth.push_str(&percent_encode(password));
        }
        host = format!("{auth}@{host}");
    }
    let scheme = if parsed.scheme.is_empty() {
        "http"
    } else {
        &parsed.scheme
    };
    unsplit_url(scheme, &host, &parsed.path, &parsed.query, &parsed.fragment)
}

fn replace_first_sid(text: &str, prefixes: &[&str]) -> String {
    let lower = text.to_ascii_lowercase();
    let bytes = text.as_bytes();
    let mut best: Option<(usize, usize)> = None;
    for pref in prefixes {
        let mut from = 0;
        while let Some(rel) = lower[from..].find(pref) {
            let start = from + rel + pref.len();
            let mut end = start;
            while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
                end += 1;
            }
            let boundary_ok = end == bytes.len() || matches!(bytes[end], b'_' | b'-');
            if end > start && boundary_ok && best.is_none_or(|(b, _)| start < b) {
                best = Some((start, end));
                break;
            }
            from = from + rel + 1;
        }
    }
    if let Some((s, e)) = best {
        format!("{}SESSION{}", &text[..s], &text[e..])
    } else {
        text.to_string()
    }
}

fn replace_first_rola_sid(text: &str) -> String {
    let bytes = text.as_bytes();
    for (i, &b) in bytes.iter().enumerate() {
        if b != b'_' {
            continue;
        }
        let start = i + 1;
        let mut end = start;
        while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
            end += 1;
        }
        if end == start {
            continue;
        }
        let rest = &text[end..];
        for tag in ["-region-", "-geo-", "-country-"] {
            if let Some(after) = rest.strip_prefix(tag)
                && after.len() >= 2
                && after.as_bytes()[0].is_ascii_alphabetic()
                && after.as_bytes()[1].is_ascii_alphabetic()
                && (after.len() == 2 || matches!(after.as_bytes()[2], b'_' | b':'))
            {
                return format!("{}SESSION{}", &text[..start], &text[end..]);
            }
        }
    }
    text.to_string()
}

/// Port of `normalize_proxy_url` (`sms_tool/proxy/entry.py:408`).
pub fn normalize_proxy_url(
    proxy: Option<String>,
    default_scheme: String,
) -> Result<String, String> {
    Ok(normalize_str(
        proxy.as_deref().unwrap_or(""),
        &default_scheme,
    ))
}

/// Port of `redact_proxy_url` (`sms_tool/proxy/entry.py:435`).
pub fn redact_proxy_url(
    proxy: Option<String>,
    empty_placeholder: String,
) -> Result<String, String> {
    Ok(redact_url_internal(
        proxy.as_deref().unwrap_or(""),
        &empty_placeholder,
    ))
}

/// Port of `strip_session_id` (`sms_tool/proxy/entry.py:666`).
pub fn strip_session_id(proxy: String) -> Result<String, String> {
    let value = normalize_str(&proxy, "http");
    if value.is_empty() {
        return Ok(String::new());
    }
    let Some(parsed) = py_urlsplit(&value) else {
        return Ok(value);
    };
    let mut username = percent_decode(&parsed.username);
    let mut password = percent_decode(&parsed.password);
    if username.is_empty() && password.is_empty() {
        return Ok(value);
    }
    username = replace_first_sid(&username, USER_SID_PREFIXES);
    username = replace_first_rola_sid(&username);
    let rx = regexes()?;
    if let Some(caps) = rx.kookeey_pw.captures(&password) {
        password = format!("{}-{}-SESSION-{}", &caps["base"], &caps["cc"], &caps["ttl"]);
    } else {
        password = replace_first_sid(&password, PW_SID_PREFIXES);
    }
    Ok(rebuild_credentials(&parsed, &username, &password, &value))
}

/// Port of `infer_proxy_country` (`sms_tool/proxy/entry.py:717`).
pub fn infer_proxy_country(proxy: String) -> Result<String, String> {
    let value = py_trim(&proxy);
    if value.is_empty() {
        return Ok(String::new());
    }
    let target = parse_proxy_internal(value, "http")
        .map(|e| proxy_to_url_internal(&e))
        .unwrap_or_else(|| value.to_string());
    let Some(parsed) = py_urlsplit(&target) else {
        return Ok(String::new());
    };
    let username = percent_decode(&parsed.username);
    let password = percent_decode(&parsed.password);
    let rx = regexes()?;
    if let Some(m) = rx
        .infer_user_region
        .captures(&username)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_ascii_uppercase());
    }
    if let Some(m) = rx
        .ipwo_custom_zone
        .captures(&username)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_ascii_uppercase());
    }
    if let Some(m) = rx
        .infer_kookeey_pw
        .captures(&password)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_ascii_uppercase());
    }
    if let Some(m) = rx
        .infer_user_tail
        .captures(&username)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_ascii_uppercase());
    }
    Ok(String::new())
}

fn py_islower(s: &str) -> bool {
    let mut has_cased = false;
    for ch in s.chars() {
        if ch.is_uppercase() {
            return false;
        }
        if ch.is_lowercase() {
            has_cased = true;
        }
    }
    has_cased
}

fn redact_url_internal(proxy: &str, empty_placeholder: &str) -> String {
    let value = normalize_str(proxy, "http");
    if value.is_empty() {
        return empty_placeholder.to_string();
    }
    let Some(parsed) = py_urlsplit(&value) else {
        return "***".to_string();
    };
    if parsed.hostname.is_empty() {
        return "***".to_string();
    }
    let mut host = if parsed.hostname.contains(':') && !parsed.hostname.starts_with('[') {
        format!("[{}]", parsed.hostname)
    } else {
        parsed.hostname
    };
    if let Some(p) = parsed.port
        && p != 0
    {
        host.push(':');
        host.push_str(&p.to_string());
    }
    let netloc = if parsed.has_auth {
        format!("***:***@{host}")
    } else {
        host
    };
    let scheme = if parsed.scheme.is_empty() {
        "http"
    } else {
        &parsed.scheme
    };
    unsplit_url(
        scheme,
        &netloc,
        &parsed.path,
        &parsed.query,
        &parsed.fragment,
    )
}

/// Port of `_mask_credentials` (`sms_tool/proxy/entry.py:52`).
pub fn _mask_credentials(value: String) -> Result<String, String> {
    if !value.contains(':') {
        return Ok(value);
    }
    let rx = regexes()?;
    let mut text = value;
    if text.contains("://") {
        if text.contains('@') {
            text = rx.mask_1.replace_all(&text, "${1}***:***@").into_owned();
        }
        if text.bytes().filter(|&b| b == b':').count() >= 3 {
            text = rx.mask_2.replace_all(&text, "${1}:***:***").into_owned();
        }
    }
    if text.contains('@') && text.contains(':') {
        text = rx.mask_3.replace_all(&text, "***:***@").into_owned();
    }
    if text.bytes().filter(|&b| b == b':').count() >= 3 {
        text = rx.mask_4.replace_all(&text, "${1}:***:***").into_owned();
        if text.bytes().filter(|&b| b == b':').count() >= 3 {
            text = rx.mask_5.replace_all(&text, "***:***:${3}").into_owned();
        }
    }
    Ok(text)
}

/// Port of `redact_proxy_text` (`sms_tool/proxy/entry.py:499`).
pub fn redact_proxy_text(value: Option<String>, proxy: Option<String>) -> Result<String, String> {
    let mut text = value.unwrap_or_default();
    let proxy_s = proxy.unwrap_or_default();
    let raw = py_trim(&proxy_s);
    let normalized = normalize_str(&proxy_s, "http");
    if !normalized.is_empty() {
        let redacted_canonical = redact_url_internal(&normalized, "");
        if !raw.is_empty() {
            text = text.replace(raw, &redacted_canonical);
        }
        text = text.replace(&normalized, &redacted_canonical);
        if let Some(without_slash) = normalized.strip_suffix('/') {
            text = text.replace(without_slash, &redacted_canonical);
        }
    }
    let rx = regexes()?;
    if text.contains("://") && text.contains('@') {
        text = rx
            .redact_url_auth
            .replace_all(&text, "${1}***:***@")
            .into_owned();
    }
    if text.bytes().filter(|&b| b == b':').count() >= 3 {
        text = rx
            .redact_host_port_auth
            .replace_all(&text, "${1}:***:***")
            .into_owned();
    }
    Ok(text)
}

/// Port of `retarget_region` (`sms_tool/proxy/entry.py:582`).
pub fn retarget_region(proxy: String, iso_code: String) -> Result<String, String> {
    let iso = py_trim(&iso_code).to_uppercase();
    if proxy.is_empty() || iso.is_empty() {
        return Ok(proxy);
    }
    let Some(parsed) = py_urlsplit(&proxy) else {
        return Ok(proxy);
    };
    let mut username = percent_decode(&parsed.username);
    let mut password = percent_decode(&parsed.password);
    if username.is_empty() && password.is_empty() {
        return Ok(proxy);
    }
    let rx = regexes()?;
    let mut changed = false;
    if let Some(caps) = rx.user_region_retarget.captures(&username) {
        let m = caps.get(0).map(|m| (m.start(), m.end()));
        if let Some((start, end)) = m {
            let replacement = format!(
                "{}{}{}{}{}",
                &caps["lead"], &caps["tag"], &caps["sep"], iso, &caps["tail"]
            );
            username.replace_range(start..end, &replacement);
            changed = true;
        }
    }
    if let Some(caps) = rx.ipwo_retarget.captures(&username) {
        let m = caps.get(0).map(|m| (m.start(), m.end()));
        if let Some((start, end)) = m {
            let replacement = format!("{}{}{}", &caps["prefix"], iso, &caps["tail"]);
            username.replace_range(start..end, &replacement);
            changed = true;
        }
    }
    if let Some(caps) = rx.kookeey_pw.captures(&password) {
        password = format!(
            "{}-{}-{}-{}",
            &caps["base"], iso, &caps["sid"], &caps["ttl"]
        );
        changed = true;
    } else if let Some(caps) = rx.pw_region_retarget.captures(&password) {
        let m = caps.get(0).map(|m| (m.start(), m.end()));
        if let Some((start, end)) = m {
            let cc_out = if py_islower(&caps["cc"]) {
                iso.to_lowercase()
            } else {
                iso.clone()
            };
            let replacement = format!("{}{}{}", &caps["prefix"], cc_out, &caps["tail"]);
            password.replace_range(start..end, &replacement);
            changed = true;
        }
    }
    if !changed {
        return Ok(proxy);
    }
    if parsed.hostname.is_empty() {
        let cleaned: String = proxy
            .chars()
            .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
            .collect();
        return Ok(cleaned);
    }
    Ok(rebuild_credentials(&parsed, &username, &password, &proxy))
}

/// Port of `infer_region` (`sms_tool/proxy/entry.py:735`).
pub fn infer_region(proxy: String) -> Result<String, String> {
    if proxy.is_empty() {
        return Ok(String::new());
    }
    let Ok(parsed) = py_urlsplit_parts(&proxy) else {
        return Ok(String::new());
    };
    let username = percent_decode(&parsed.username);
    let password = percent_decode(&parsed.password);
    let rx = regexes()?;
    if let Some(m) = rx
        .infer_user_region
        .captures(&username)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_uppercase());
    }
    if let Some(m) = rx
        .ipwo_custom_zone
        .captures(&username)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_uppercase());
    }
    if let Some(m) = rx
        .infer_kookeey_pw
        .captures(&password)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_uppercase());
    }
    if let Some(m) = rx
        .infer_user_tail
        .captures(&username)
        .and_then(|c| c.get(1))
    {
        return Ok(m.as_str().to_uppercase());
    }
    Ok(String::new())
}

pub type ProxyTuple = (String, u16, String, String, String, String);

const DIGITS: &[u8] = b"0123456789";
const ALNUM: &[u8] = b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789";
const MIN_STICKY_SID_LENGTH: usize = 8;

struct EntropyStream {
    buf: Vec<u8>,
    pos: usize,
    counter: u64,
}

impl EntropyStream {
    fn new(seed: Vec<u8>) -> Self {
        let buf = if seed.is_empty() {
            Sha256::digest(b"sms-kernel-rs-default-seed").to_vec()
        } else {
            seed
        };
        Self {
            buf,
            pos: 0,
            counter: 0,
        }
    }

    fn next_u32(&mut self) -> u32 {
        if self.pos + 4 > self.buf.len() {
            let mut hasher = Sha256::new();
            hasher.update(&self.buf);
            hasher.update(self.counter.to_le_bytes());
            self.counter = self.counter.wrapping_add(1);
            self.buf = hasher.finalize().to_vec();
            self.pos = 0;
        }
        let val = u32::from_le_bytes([
            self.buf[self.pos],
            self.buf[self.pos + 1],
            self.buf[self.pos + 2],
            self.buf[self.pos + 3],
        ]);
        self.pos += 4;
        val
    }

    fn session_id(&mut self, length: usize, digits_only: bool, avoid: &str) -> String {
        let alphabet = if digits_only { DIGITS } else { ALNUM };
        let size = length.max(1);
        let mut out = Vec::with_capacity(size);
        for _ in 0..size {
            let idx = (self.next_u32() as usize) % alphabet.len();
            out.push(alphabet[idx]);
        }
        if out.as_slice() == avoid.as_bytes()
            && let Some(last) = out.last_mut()
            && let Some(pos) = alphabet.iter().position(|&b| b == *last)
        {
            *last = alphabet[(pos + 1) % alphabet.len()];
        }
        String::from_utf8(out).unwrap_or_default()
    }
}

fn find_first_sid_span(text: &str, prefixes: &[&str]) -> Option<(usize, usize)> {
    let lower = text.to_ascii_lowercase();
    let bytes = text.as_bytes();
    let mut best: Option<(usize, usize)> = None;
    for pref in prefixes {
        let mut from = 0;
        while let Some(rel) = lower[from..].find(pref) {
            let start = from + rel + pref.len();
            let mut end = start;
            while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
                end += 1;
            }
            let boundary_ok = end == bytes.len() || matches!(bytes[end], b'_' | b'-');
            if end > start && boundary_ok && best.is_none_or(|(b, _)| start < b) {
                best = Some((start, end));
                break;
            }
            from = from + rel + 1;
        }
    }
    best
}

fn find_first_rola_sid_span(text: &str) -> Option<(usize, usize)> {
    let bytes = text.as_bytes();
    for (i, &b) in bytes.iter().enumerate() {
        if b != b'_' {
            continue;
        }
        let start = i + 1;
        let mut end = start;
        while end < bytes.len() && bytes[end].is_ascii_alphanumeric() {
            end += 1;
        }
        if end == start {
            continue;
        }
        let rest = &text[end..];
        for tag in ["-region-", "-geo-", "-country-"] {
            if let Some(after) = rest.strip_prefix(tag)
                && after.len() >= 2
                && after.as_bytes()[0].is_ascii_alphabetic()
                && after.as_bytes()[1].is_ascii_alphabetic()
                && (after.len() == 2 || matches!(after.as_bytes()[2], b'_' | b':'))
            {
                return Some((start, end));
            }
        }
    }
    None
}

fn parse_raw_clean(raw: &str) -> String {
    let trimmed = py_trim(raw);
    if trimmed.contains('：') {
        trimmed.replace('：', ":")
    } else {
        trimmed.to_string()
    }
}

/// Port of `parse_proxy` (`sms_tool/proxy/entry.py:161`).
pub fn parse_proxy_tuple(
    raw: Option<String>,
    default_scheme: String,
) -> Result<Option<ProxyTuple>, String> {
    let Some(text) = raw else {
        return Ok(None);
    };
    let clean = parse_raw_clean(&text);
    if clean.is_empty() {
        return Ok(None);
    }
    parse_proxy_checked(&clean, &default_scheme).map(|entry| {
        entry.map(|e| {
            (
                e.host,
                e.port,
                e.username,
                e.password,
                e.scheme.to_string(),
                clean,
            )
        })
    })
}

/// Port of `parse_proxy_list` (`sms_tool/proxy/entry.py:890`).
pub fn parse_proxy_list_tuples(
    items: Vec<String>,
    default_scheme: String,
) -> Result<Vec<ProxyTuple>, String> {
    let mut entries: Vec<ProxyTuple> = Vec::with_capacity(items.len());
    // The password belongs in the key: providers like Kookeey/IPRoyal carry the
    // sticky session id in the password (``pass-US-sid123-5m``), so leaving it
    // out collapsed an N-session pool into one exit (2026-12-28 scan X1).
    let mut seen: HashSet<(String, String, u16, String, String)> = HashSet::with_capacity(items.len());
    for raw in items {
        let clean = parse_raw_clean(&raw);
        if clean.is_empty() {
            continue;
        }
        let Some(entry) = parse_proxy_checked(&clean, &default_scheme)? else {
            continue;
        };
        let key = (
            entry.scheme.to_string(),
            entry.host.clone(),
            entry.port,
            entry.username.clone(),
            entry.password.clone(),
        );
        if !seen.insert(key) {
            continue;
        }
        entries.push((
            entry.host,
            entry.port,
            entry.username,
            entry.password,
            entry.scheme.to_string(),
            clean,
        ));
    }
    Ok(entries)
}

/// Deduplicated batch normalization matching `sms_tool/proxy/entry.py::normalize_proxy_url_batch`.
pub fn normalize_proxy_url_batch(
    items: Vec<String>,
    default_scheme: String,
) -> Result<Vec<String>, String> {
    let mut out = Vec::with_capacity(items.len());
    let mut seen: HashSet<String> = HashSet::with_capacity(items.len());
    for raw in items {
        let trimmed = py_trim(&raw);
        if trimmed.is_empty() {
            continue;
        }
        let proxy = normalize_str(trimmed, &default_scheme);
        if !proxy.is_empty() && seen.insert(proxy.clone()) {
            out.push(proxy);
        }
    }
    Ok(out)
}

/// Batch extractor returning `(sorted_endpoints, sorted_credentials)` matching
/// `sms_tool/proxy/registry.py::{endpoints_of, _credentials}`.
pub fn proxy_endpoints_batch(items: Vec<String>) -> Result<(Vec<String>, Vec<String>), String> {
    let mut endpoints_set: HashSet<String> = HashSet::with_capacity(items.len());
    let mut creds_set: HashSet<String> = HashSet::with_capacity(items.len());
    for raw in items {
        let trimmed = py_trim(&raw);
        if trimmed.is_empty() {
            continue;
        }
        let clean = parse_raw_clean(trimmed);
        if let Some(entry) = parse_proxy_checked(&clean, "http")?
            && !entry.host.is_empty()
            && entry.port != 0
        {
            endpoints_set.insert(format!("{}:{}", entry.host.to_lowercase(), entry.port));
            creds_set.insert(proxy_to_url_internal(&entry));
        } else {
            endpoints_set.insert(trimmed.to_string());
        }
    }
    let mut endpoints: Vec<String> = endpoints_set.into_iter().collect();
    endpoints.sort();
    let mut creds: Vec<String> = creds_set.into_iter().collect();
    creds.sort();
    Ok((endpoints, creds))
}

/// Port of `rotate_session` (`sms_tool/proxy/entry.py:620`).
pub fn rotate_session(proxy: String, iso_code: String, entropy: Vec<u8>) -> Result<String, String> {
    if proxy.is_empty() {
        return Ok(proxy);
    }
    let iso = py_trim(&iso_code).to_uppercase();
    let Some(parsed) = py_urlsplit(&proxy) else {
        return Ok(proxy);
    };
    let mut username = percent_decode(&parsed.username);
    let mut password = percent_decode(&parsed.password);
    if username.is_empty() && password.is_empty() {
        return Ok(proxy);
    }
    let rx = regexes()?;
    let mut rng = EntropyStream::new(entropy);
    let mut changed = false;

    if !iso.is_empty() {
        if let Some(caps) = rx.user_region_retarget.captures(&username)
            && let Some(m) = caps.get(0)
        {
            let replacement = format!(
                "{}{}{}{}{}",
                &caps["lead"], &caps["tag"], &caps["sep"], iso, &caps["tail"]
            );
            username.replace_range(m.start()..m.end(), &replacement);
            changed = true;
        }
        if let Some(caps) = rx.ipwo_retarget.captures(&username)
            && let Some(m) = caps.get(0)
        {
            let replacement = format!("{}{}{}", &caps["prefix"], iso, &caps["tail"]);
            username.replace_range(m.start()..m.end(), &replacement);
            changed = true;
        }
    }

    if let Some((start, end)) = find_first_sid_span(&username, USER_SID_PREFIXES) {
        let old = username[start..end].to_string();
        let digits_only = !old.is_empty() && old.bytes().all(|b| b.is_ascii_digit());
        let next = rng.session_id(old.len().max(MIN_STICKY_SID_LENGTH), digits_only, &old);
        username.replace_range(start..end, &next);
        changed = true;
    }

    if let Some((start, end)) = find_first_rola_sid_span(&username) {
        let old = username[start..end].to_string();
        let digits_only = !old.is_empty() && old.bytes().all(|b| b.is_ascii_digit());
        let next = rng.session_id(old.len().max(MIN_STICKY_SID_LENGTH), digits_only, &old);
        username.replace_range(start..end, &next);
        changed = true;
    }

    if let Some(caps) = rx.kookeey_pw.captures(&password) {
        let country = if iso.is_empty() {
            caps["cc"].to_uppercase()
        } else {
            iso
        };
        let old_sid = &caps["sid"];
        let digits_only = !old_sid.is_empty() && old_sid.bytes().all(|b| b.is_ascii_digit());
        let next = rng.session_id(
            old_sid.len().max(MIN_STICKY_SID_LENGTH),
            digits_only,
            old_sid,
        );
        password = format!("{}-{}-{}-{}", &caps["base"], country, next, &caps["ttl"]);
        changed = true;
    } else {
        if !iso.is_empty()
            && let Some(caps) = rx.pw_region_retarget.captures(&password)
            && let Some(m) = caps.get(0)
        {
            let cc_out = if py_islower(&caps["cc"]) {
                iso.to_lowercase()
            } else {
                iso
            };
            let replacement = format!("{}{}{}", &caps["prefix"], cc_out, &caps["tail"]);
            password.replace_range(m.start()..m.end(), &replacement);
            changed = true;
        }
        if let Some((start, end)) = find_first_sid_span(&password, PW_SID_PREFIXES) {
            let old = password[start..end].to_string();
            let digits_only = !old.is_empty() && old.bytes().all(|b| b.is_ascii_digit());
            let next = rng.session_id(old.len().max(MIN_STICKY_SID_LENGTH), digits_only, &old);
            password.replace_range(start..end, &next);
            changed = true;
        }
    }

    if !changed {
        return Ok(proxy);
    }
    if parsed.hostname.is_empty() {
        let cleaned: String = proxy
            .chars()
            .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
            .collect();
        return Ok(cleaned);
    }
    Ok(rebuild_credentials(&parsed, &username, &password, &proxy))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn normalizes_redacts_strips_and_infers_country() {
        let raw = "geo.iproyal.com:12321:myuser:mypass_country-de_session-11223344_lifetime-30m";
        let norm = normalize_proxy_url(Some(raw.into()), "http".into()).expect("norm");
        assert_eq!(
            norm,
            "http://myuser:mypass_country-de_session-11223344_lifetime-30m@geo.iproyal.com:12321"
        );
        assert_eq!(
            redact_proxy_url(Some(raw.into()), "DIRECT".into()).expect("red"),
            "http://***:***@geo.iproyal.com:12321"
        );
        assert_eq!(
            strip_session_id(raw.into()).expect("strip"),
            "http://myuser:mypass_country-de_session-SESSION_lifetime-30m@geo.iproyal.com:12321"
        );
        assert_eq!(
            infer_proxy_country("http://user-country-jp-session-9988:pw@gate.example:7000".into())
                .expect("cc"),
            "JP"
        );
        assert_eq!(
            _mask_credentials("http://alice:p@ss@gw.example:8080".into()).expect("mask"),
            "http://***:***@gw.example:8080"
        );
        assert_eq!(
            redact_proxy_text(
                Some("err via http://u1:s1@gw.example:8080/".into()),
                Some("http://u1:s1@gw.example:8080/".into()),
            )
            .expect("redact_text"),
            "err via http://***:***@gw.example:8080/"
        );
        assert_eq!(
            retarget_region(
                "http://user-region-US-sid-abc123:pw@gw.example:8080".into(),
                "jp".into(),
            )
            .expect("retarget"),
            "http://user-region-JP-sid-abc123:pw@gw.example:8080"
        );
        assert_eq!(
            infer_region("http://acct_custom_zone_DE_s1:pw@ipwo.example:9000".into())
                .expect("region"),
            "DE"
        );
        let batch_norm = normalize_proxy_url_batch(
            vec![
                "geo.example:2000:u1:p1".into(),
                "http://u1:p1@geo.example:2000".into(),
                "socks5h://u2:p2@geo2.example:3000".into(),
            ],
            "http".into(),
        )
        .expect("norm_batch");
        assert_eq!(
            batch_norm,
            vec![
                "http://u1:p1@geo.example:2000".to_string(),
                "socks5h://u2:p2@geo2.example:3000".to_string(),
            ]
        );
        let (eps, creds) = proxy_endpoints_batch(vec![
            "socks5h://u1:p1@Geo.Example:2000".into(),
            "socks5h://u2:p2@geo.example:2000".into(),
            "raw-unparseable".into(),
        ])
        .expect("ep_batch");
        assert_eq!(eps, vec!["geo.example:2000", "raw-unparseable"]);
        assert_eq!(creds.len(), 2);

        let rola_rotated = rotate_session(
            "http://SYNTHACCT7tbr_1-country-vn:pw@gate.rola.vip:2000".into(),
            "".into(),
            (0u8..32u8).collect(),
        )
        .expect("rola_rotate");
        assert_eq!(
            rola_rotated,
            "http://SYNTHACCT7tbr_62840628-country-vn:pw@gate.rola.vip:2000"
        );
    }
}
