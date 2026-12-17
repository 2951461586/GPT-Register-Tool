//! Rust port of hot fingerprint header helpers in `sms_tool/transport/auth_headers.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::Regex;
use serde_json::Value;

const ACCEPT_ENCODING_ZSTD: &str = "gzip, deflate, br, zstd";
const ACCEPT_ENCODING_NO_ZSTD: &str = "gzip, deflate, br";

#[inline]
fn is_py_ws(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\x1c'..='\x1f')
}

fn browser_version_re() -> Result<&'static Regex, String> {
    static RE: OnceLock<Result<Regex, String>> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"\A[a-z]+(\d+)").map_err(|e| format!("ValueError: {e}")))
        .as_ref()
        .map_err(Clone::clone)
}

fn browser_family_inner(impersonate: &str) -> &'static str {
    let lower = impersonate.to_lowercase();
    if lower.starts_with("firefox") {
        "firefox"
    } else if lower.starts_with("chrome") {
        "chrome"
    } else if lower.starts_with("safari") {
        "safari"
    } else if lower.starts_with("edge") {
        "edge"
    } else {
        "chrome"
    }
}

/// Exact Python `int(s)` base-10 parser (supports sign, underscores, Unicode Nd digits).
/// Returns `Ok(Some(i128))` for fits-in-i128, `Ok(None)` for valid huge int (positive/negative sign bool).
fn parse_py_int_base10(raw: &str) -> Option<(bool, Option<i128>)> {
    let s = raw.trim_matches(is_py_ws);
    if s.is_empty() {
        return None;
    }
    let (neg, body) = if let Some(r) = s.strip_prefix('-') {
        (true, r)
    } else if let Some(r) = s.strip_prefix('+') {
        (false, r)
    } else {
        (false, s)
    };
    if body.is_empty() || body.starts_with('_') || body.ends_with('_') {
        return None;
    }
    let mut digits = String::with_capacity(body.len());
    let mut prev_us = false;
    for ch in body.chars() {
        if ch == '_' {
            if prev_us {
                return None;
            }
            prev_us = true;
            continue;
        }
        prev_us = false;
        let d = unicode_decimal_digit(ch)?;
        digits.push((b'0' + d) as char);
    }
    if digits.is_empty() {
        return None;
    }
    let trimmed = digits.trim_start_matches('0');
    if trimmed.is_empty() {
        return Some((false, Some(0)));
    }
    let parsed = if neg {
        format!("-{trimmed}").parse::<i128>().ok()
    } else {
        trimmed.parse::<i128>().ok()
    };
    Some((neg, parsed))
}

#[inline]
fn unicode_decimal_digit(ch: char) -> Option<u8> {
    if ch.is_ascii_digit() {
        return Some((ch as u32 - '0' as u32) as u8);
    }
    // Match Unicode General Category Nd decimal digits (Python `int()` & `\d`).
    let cp = ch as u32;
    const RANGES: &[u32] = &[
        0x0660, 0x06F0, 0x07C0, 0x0966, 0x09E6, 0x0A66, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6,
        0x0D66, 0x0DE6, 0x0E50, 0x0ED0, 0x0F20, 0x1040, 0x1090, 0x17E0, 0x1810, 0x1946, 0x19D0,
        0x1A80, 0x1A90, 0x1B50, 0x1BB0, 0x1C40, 0x1C50, 0xA620, 0xA8D0, 0xA900, 0xA9D0, 0xA9F0,
        0xAA50, 0xABF0, 0xFF10, 0x104A0, 0x10D30, 0x11066, 0x110F0, 0x11136, 0x111D0, 0x112F0,
        0x11450, 0x114D0, 0x11650, 0x116C0, 0x11730, 0x118E0, 0x11950, 0x11C50, 0x11D50, 0x11DA0,
        0x11F50, 0x16A60, 0x16AC0, 0x16B50, 0x1D7CE, 0x1D7D8, 0x1D7E2, 0x1D7EC, 0x1D7F6, 0x1E140,
        0x1E2F0, 0x1E4F0, 0x1E950, 0x1FBF0,
    ];
    for &base in RANGES {
        if cp >= base && cp < base + 10 {
            return Some((cp - base) as u8);
        }
    }
    None
}

fn safari_version_gte(impersonate: &str, floor_major: i128, floor_minor: i128) -> bool {
    let lower = impersonate.trim_matches(is_py_ws).to_lowercase();
    let token = lower.strip_prefix("safari").unwrap_or(&lower);
    let token = token.strip_suffix("_ios").unwrap_or(token);
    if token.is_empty() {
        return false;
    }
    let (major_s, minor_s) = if let Some((maj, min)) = token.split_once('_') {
        (maj, if min.is_empty() { "0" } else { min })
    } else if token.chars().count() > 2 {
        let split_byte = token
            .char_indices()
            .nth(2)
            .map(|(idx, _)| idx)
            .unwrap_or(token.len());
        (&token[..split_byte], &token[split_byte..])
    } else {
        (token, "0")
    };
    let Some((maj_neg, maj_opt)) = parse_py_int_base10(major_s) else {
        return false;
    };
    let Some((min_neg, min_opt)) = parse_py_int_base10(minor_s) else {
        return false;
    };
    match (maj_opt, min_opt) {
        (Some(maj), Some(min)) => (maj, min) >= (floor_major, floor_minor),
        (None, _) => !maj_neg,
        (Some(maj), None) => {
            if maj != floor_major {
                maj > floor_major
            } else {
                !min_neg
            }
        }
    }
}

/// Port of `_browser_version` (`sms_tool/transport/auth_headers.py:380`).
pub fn _browser_version(impersonate: String) -> Result<String, String> {
    if impersonate.is_ascii() {
        let bytes = impersonate.as_bytes();
        let mut i = 0;
        while i < bytes.len() && bytes[i].is_ascii_alphabetic() {
            i += 1;
        }
        if i == 0 || i >= bytes.len() || !bytes[i].is_ascii_digit() {
            return Ok(String::new());
        }
        let start = i;
        while i < bytes.len() && bytes[i].is_ascii_digit() {
            i += 1;
        }
        return Ok(impersonate[start..i].to_string());
    }
    let lower = impersonate.to_lowercase();
    let re = browser_version_re()?;
    Ok(re
        .captures(&lower)
        .and_then(|c| c.get(1))
        .map(|m| m.as_str().to_string())
        .unwrap_or_default())
}

/// Port of `_full_version_list` (`sms_tool/transport/auth_headers.py:939`).
pub fn _full_version_list(sec_ch_ua: String, full_version: String) -> Result<String, String> {
    let text = sec_ch_ua.trim_matches(is_py_ws);
    if text.is_empty() {
        return Ok(String::new());
    }
    let real_build = full_version.trim_matches(is_py_ws);
    let mut parts: Vec<String> = Vec::new();
    for chunk in text.split(',') {
        let Some((brand_raw, version_raw)) = chunk.split_once(";v=") else {
            continue;
        };
        let brand = brand_raw.trim_matches(is_py_ws);
        let major = version_raw.trim_matches(is_py_ws).trim_matches('"');
        if brand.is_empty() || major.is_empty() {
            continue;
        }
        let brand_name = brand.trim_matches('"').to_lowercase();
        let full = if major.bytes().filter(|&b| b == b'.').count() == 3 {
            major.to_string()
        } else if !real_build.is_empty()
            && matches!(brand_name.as_str(), "chromium" | "google chrome")
            && real_build.starts_with(major)
            && real_build.as_bytes().get(major.len()) == Some(&b'.')
        {
            real_build.to_string()
        } else {
            format!("{major}.0.0.0")
        };
        parts.push(format!("{brand};v=\"{full}\""));
    }
    Ok(parts.join(", "))
}

/// Port of `accept_encoding_for` (`sms_tool/transport/auth_headers.py:1075`).
pub fn accept_encoding_for(impersonate: String) -> Result<String, String> {
    let family = browser_family_inner(&impersonate);
    if family == "safari" {
        return Ok(if safari_version_gte(&impersonate, 26, 3) {
            ACCEPT_ENCODING_ZSTD
        } else {
            ACCEPT_ENCODING_NO_ZSTD
        }
        .to_string());
    }
    let floor_major: i128 = match family {
        "firefox" => 126,
        "chrome" | "edge" => 123,
        _ => return Ok(ACCEPT_ENCODING_NO_ZSTD.to_string()),
    };
    let major = _browser_version(impersonate)?;
    let supported = match parse_py_int_base10(&major) {
        None => true,
        Some((_, Some(v))) => v >= floor_major,
        Some((neg, None)) => !neg,
    };
    Ok(if supported {
        ACCEPT_ENCODING_ZSTD
    } else {
        ACCEPT_ENCODING_NO_ZSTD
    }
    .to_string())
}

fn netloc_has_invalid_brackets(netloc: &str) -> bool {
    let has_open = netloc.contains('[');
    let has_close = netloc.contains(']');
    if !has_open && !has_close {
        return false;
    }
    if has_open != has_close {
        return true;
    }
    let Some(open) = netloc.find('[') else {
        return true;
    };
    let Some(close) = netloc.find(']') else {
        return true;
    };
    if close < open {
        return true;
    }
    // Reject extra '[' or ']' or invalid chars inside brackets (Python 3.12 urlsplit).
    if netloc[open + 1..].contains('[') || netloc[close + 1..].contains(']') {
        return true;
    }
    false
}

/// Port of `origin_from_referer` (`sms_tool/transport/auth_headers.py:1114`).
pub fn origin_from_referer(referer: String) -> Result<String, String> {
    if referer.is_empty() {
        return Ok(String::new());
    }
    // Python 3.12 `urllib.parse.urlsplit`: strips leading/trailing C0 control/space (<= 0x20),
    // then removes '\t', '\r', '\n'.
    let trimmed = referer.trim_matches(|c: char| (c as u32) <= 0x20);
    if trimmed.is_empty() {
        return Ok(String::new());
    }
    let cleaned_owned;
    let s = if trimmed.contains(['\t', '\r', '\n']) {
        cleaned_owned = trimmed
            .chars()
            .filter(|c| !matches!(c, '\t' | '\r' | '\n'))
            .collect::<String>();
        cleaned_owned.as_str()
    } else {
        trimmed
    };
    let Some(colon) = s.find(':') else {
        return Ok(String::new());
    };
    let cand = &s[..colon];
    if cand.is_empty()
        || !cand.as_bytes()[0].is_ascii_alphabetic()
        || !cand
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'+' | b'-' | b'.'))
    {
        return Ok(String::new());
    }
    let rest = &s[colon + 1..];
    let Some(after_slashes) = rest.strip_prefix("//") else {
        return Ok(String::new());
    };
    let end = after_slashes
        .find(['/', '?', '#'])
        .unwrap_or(after_slashes.len());
    let netloc = &after_slashes[..end];
    if netloc.is_empty() || netloc_has_invalid_brackets(netloc) {
        return Ok(String::new());
    }
    let scheme = cand.to_ascii_lowercase();
    Ok(format!("{scheme}://{netloc}"))
}

fn chatgpt_doc_version_regexes() -> &'static [Regex; 3] {
    static RES: OnceLock<[Regex; 3]> = OnceLock::new();
    RES.get_or_init(|| {
        [
            Regex::new(r#"(?i)data-seq=["']([0-9]+\.[0-9]+\.[0-9]+)["']"#).expect("seq re"),
            Regex::new(r#"(?i)"clientVersion"\s*:\s*"([0-9]+\.[0-9]+\.[0-9]+)""#)
                .expect("clientVersion re"),
            Regex::new(r#"(?i)data-build=["']([A-Za-z0-9._-]{6,64})["']"#).expect("build re"),
        ]
    })
}

/// Extract ChatGPT web client version from login/prime HTML without touching Python state.
pub fn extract_chatgpt_client_version_str(text: &str) -> String {
    if text.is_empty() {
        return String::new();
    }
    for re in chatgpt_doc_version_regexes() {
        if let Some(cap) = re.captures(text)
            && let Some(m) = cap.get(1)
        {
            let version = m.as_str().trim_matches(is_py_ws);
            if !version.is_empty() {
                return version.to_string();
            }
        }
    }
    String::new()
}

pub fn _extract_chatgpt_client_version(html: Option<String>) -> Result<String, String> {
    Ok(extract_chatgpt_client_version_str(
        html.as_deref().unwrap_or(""),
    ))
}

fn py_val_truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn py_val_str_or_empty(v: Option<&Value>) -> String {
    if !py_val_truthy(v) {
        return String::new();
    }
    match v.expect("truthy") {
        Value::Bool(true) => "True".to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

fn py_repr_str(s: &str) -> String {
    let use_double = s.contains('\'') && !s.contains('"');
    let quote = if use_double { '"' } else { '\'' };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for ch in s.chars() {
        match ch {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if (c as u32) < 0x20 || (c as u32) == 0x7f => {
                out.push_str(&format!("\\x{:02x}", c as u32));
            }
            c => out.push(c),
        }
    }
    out.push(quote);
    out
}

fn platform_class_inner(impersonate: &str) -> &'static str {
    let token = impersonate.to_lowercase();
    if token.ends_with("_ios") {
        "ios"
    } else if token.ends_with("_android") {
        "android"
    } else if token.ends_with("_macos")
        || matches!(
            token.as_str(),
            "chrome150" | "chrome150_macos" | "chrome151_macos" | "chrome152_macos" | "chrome154"
        )
        || browser_family_inner(&token) == "safari"
    {
        "macos"
    } else {
        "windows"
    }
}

pub fn validate_protocol_fingerprint(fingerprint: Value) -> Result<Vec<String>, String> {
    let Value::Object(map) = fingerprint else {
        return Err("TypeError: fingerprint must be a mapping".to_string());
    };
    let impersonate = py_val_str_or_empty(map.get("impersonate"));
    let platform_class = platform_class_inner(&impersonate);
    let mut issues: Vec<String> = Vec::new();

    // 1) Platform block
    let platform = py_val_str_or_empty(map.get("navigator_platform"));
    let expected_platform = match platform_class {
        "windows" => "Win32",
        "macos" => "MacIntel",
        "ios" => "iPhone",
        _ => "",
    };
    if !expected_platform.is_empty() && platform != expected_platform {
        issues.push(format!(
            "navigator_platform {} does not match '{}' profile",
            py_repr_str(&platform),
            platform_class
        ));
    }
    let touch_str = if py_val_truthy(map.get("max_touch_points")) {
        py_val_str_or_empty(map.get("max_touch_points"))
    } else {
        "0".to_string()
    };
    match parse_py_int_base10(&touch_str) {
        None => {
            issues.push("max_touch_points must be an integer".to_string());
        }
        Some((neg, opt_val)) => {
            let touch = opt_val.unwrap_or(if neg { -1 } else { 1 });
            if platform_class == "ios" && touch <= 0 {
                issues.push("iOS profile reports max_touch_points=0".to_string());
            } else if matches!(platform_class, "windows" | "macos") && touch != 0 {
                issues.push(format!("desktop profile reports max_touch_points={touch}"));
            }
        }
    }

    // 2) Screen block
    let screen = py_val_str_or_empty(map.get("screen"));
    let parsed_wh = screen.split_once('x').and_then(|(w, h)| {
        let (_, wv) = parse_py_int_base10(w)?;
        let (_, hv) = parse_py_int_base10(h)?;
        Some((wv?, hv?))
    });
    match parsed_wh {
        None => {
            issues.push(format!("screen {} is not WxH", py_repr_str(&screen)));
        }
        Some((width, height)) => {
            let bounds = match platform_class {
                "windows" => Some(((1024i128, 5120i128), (600i128, 2880i128))),
                "macos" => Some(((1280, 3840), (720, 2400))),
                "ios" => Some(((320, 500), (480, 1000))),
                "android" => Some(((320, 520), (480, 1000))),
                _ => None,
            };
            if let Some(((wl, wh), (hl, hh))) = bounds
                && (!(wl..=wh).contains(&width) || !(hl..=hh).contains(&height))
            {
                issues.push(format!(
                    "screen {screen} is implausible for a {platform_class} profile"
                ));
            }
        }
    }
    let dpr_raw = if py_val_truthy(map.get("device_pixel_ratio")) {
        py_val_str_or_empty(map.get("device_pixel_ratio"))
    } else {
        "0".to_string()
    };
    let dpr = dpr_raw.trim_matches(is_py_ws).parse::<f64>().unwrap_or(0.0);
    let dpr = if dpr.is_nan() { 0.0 } else { dpr };
    if dpr <= 0.0 {
        issues.push("device_pixel_ratio must be positive".to_string());
    } else if platform_class == "ios" && dpr < 2.0 {
        let dpr_fmt = if dpr.fract() == 0.0 && dpr.abs() < 1e16 {
            format!("{dpr:.1}")
        } else {
            format!("{dpr}")
        };
        issues.push(format!("iOS profile reports device_pixel_ratio={dpr_fmt}"));
    }

    // 3) Locale block
    let lang_owned = py_val_str_or_empty(map.get("lang"));
    let lang = lang_owned.trim_matches(is_py_ws);
    let lang_full_owned = py_val_str_or_empty(map.get("lang_full"));
    let lang_full = lang_full_owned.trim_matches(is_py_ws);
    if lang.is_empty() {
        issues.push("lang must not be blank".to_string());
    } else if !lang_full.is_empty() && !lang_full.to_lowercase().starts_with(&lang.to_lowercase()) {
        issues.push(format!(
            "lang_full {} does not start with lang {}",
            py_repr_str(lang_full),
            py_repr_str(lang)
        ));
    }
    let tz_owned = py_val_str_or_empty(map.get("timezone"));
    let timezone = tz_owned.trim_matches(is_py_ws);
    if timezone.is_empty() {
        issues.push("timezone must not be blank".to_string());
    } else if !timezone.contains('/') && !timezone.eq_ignore_ascii_case("UTC") {
        issues.push(format!(
            "timezone {} is not an IANA name",
            py_repr_str(timezone)
        ));
    }
    let off_raw = if py_val_truthy(map.get("timezone_offset_minutes")) {
        py_val_str_or_empty(map.get("timezone_offset_minutes"))
    } else {
        "0".to_string()
    };
    let offset = parse_py_int_base10(&off_raw)
        .and_then(|(_, v)| v)
        .unwrap_or(0);
    if !(-720..=840).contains(&offset) {
        issues.push(format!("timezone_offset_minutes={offset} is out of range"));
    }

    Ok(issues)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn full_version_list_expands_brands() {
        let out = _full_version_list(
            r#""Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146""#.into(),
            "146.0.7680.178".into(),
        )
        .expect("ok");
        assert_eq!(
            out,
            r#""Chromium";v="146.0.7680.178", "Not-A.Brand";v="24.0.0.0", "Google Chrome";v="146.0.7680.178""#
        );
    }

    #[test]
    fn accept_encoding_and_origin_match_expected() {
        assert_eq!(
            accept_encoding_for("firefox144".into()).expect("ok"),
            ACCEPT_ENCODING_ZSTD
        );
        assert_eq!(
            accept_encoding_for("safari18_4".into()).expect("ok"),
            ACCEPT_ENCODING_NO_ZSTD
        );
        assert_eq!(
            accept_encoding_for("safari26_3".into()).expect("ok"),
            ACCEPT_ENCODING_ZSTD
        );
        assert_eq!(
            origin_from_referer("https://auth.openai.com/log-in?foo=1".into()).expect("ok"),
            "https://auth.openai.com"
        );
    }
}
