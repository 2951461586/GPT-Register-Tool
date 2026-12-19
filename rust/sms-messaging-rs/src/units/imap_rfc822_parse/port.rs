//! Rust port of Outlook IMAP RFC822/MIME parsing, RFC 2047 header decoding,
//! IMAP folder discovery, and CFWorker RFC822 body extraction from
//! `sms_tool/providers/outlook_imap_client.py` and `cfworker_client.py`.

#![forbid(unsafe_code)]

use std::collections::HashMap;
use std::sync::OnceLock;

use regex::Regex;
use serde_json::{Map, Value};

use crate::units::cfworker_html::port::{_display_text, html_unescape};

const CP1252_EXTRA: [char; 32] = [
    '\u{20AC}', '\u{0081}', '\u{201A}', '\u{0192}', '\u{201E}', '\u{2026}', '\u{2020}', '\u{2021}',
    '\u{02C6}', '\u{2030}', '\u{0160}', '\u{2039}', '\u{0152}', '\u{008D}', '\u{017D}', '\u{008F}',
    '\u{0090}', '\u{2018}', '\u{2019}', '\u{201C}', '\u{201D}', '\u{2022}', '\u{2013}', '\u{2014}',
    '\u{02DC}', '\u{2122}', '\u{0161}', '\u{203A}', '\u{0153}', '\u{009D}', '\u{017E}', '\u{0178}',
];

fn email_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
        Regex::new(r"(?i)[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}").expect("valid regex")
    })
}

fn tag_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
    RE.get_or_init(|| Regex::new(r"(?s)<[^>]+>").expect("valid regex"))
}

fn rfc822_header_probe_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?mi)^(from|subject|content-type|mime-version|received|dkim-signature|arc-|return-path|sender|to|date):")
        // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
            .expect("valid regex")
    })
}

fn folder_quoted_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
    RE.get_or_init(|| Regex::new(r#""([^"]+)"\s*$"#).expect("valid regex"))
}

fn folder_bare_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
    RE.get_or_init(|| Regex::new(r"\s(\S+)\s*$").expect("valid regex"))
}

fn rfc2047_word_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    // INFALLIBLE: literal regex pattern was valid before this call and cannot fail
    RE.get_or_init(|| Regex::new(r"=\?([^?]*?)\?([qQbB])\?(.*?)\?=").expect("valid regex"))
}

#[inline]
fn is_py_ws(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\x1c'..='\x1f')
}

fn decode_bytes_charset(bytes: &[u8], charset: &str) -> Option<String> {
    let norm = charset
        .trim()
        .trim_matches('"')
        .trim_matches('\'')
        .to_ascii_lowercase();
    match norm.as_str() {
        "" | "utf-8" | "utf8" | "utf_8" | "utf" | "utf-" | "utf_" | "us-ascii" | "us_ascii"
        | "ascii" => Some(String::from_utf8_lossy(bytes).into_owned()),
        "iso-8859-1" | "iso8859-1" | "iso_8859-1" | "iso_8859_1" | "iso-8859_1" | "iso8859_1"
        | "latin-1" | "latin1" | "latin_1" | "l1" => {
            Some(bytes.iter().map(|&b| b as char).collect())
        }
        "windows-1252" | "windows_1252" | "cp1252" | "win-1252" | "win_1252" => Some(
            bytes
                .iter()
                .map(|&b| {
                    if (0x80..=0x9F).contains(&b) {
                        CP1252_EXTRA[(b - 0x80) as usize]
                    } else {
                        b as char
                    }
                })
                .collect(),
        ),
        _ => None,
    }
}

fn py_email_str_bytes(text: &str) -> Vec<u8> {
    let mut out = Vec::with_capacity(text.len());
    let mut buf = [0u8; 4];
    for ch in text.chars() {
        let code = ch as u32;
        if code <= 0xFF {
            out.push(code as u8);
        } else {
            out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
        }
    }
    out
}

fn b64_val(b: u8) -> Option<u8> {
    match b {
        b'A'..=b'Z' => Some(b - b'A'),
        b'a'..=b'z' => Some(b - b'a' + 26),
        b'0'..=b'9' => Some(b - b'0' + 52),
        b'+' => Some(62),
        b'/' => Some(63),
        _ => None,
    }
}

fn decode_base64_lenient(input: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(input.len() * 3 / 4);
    let mut buf: u32 = 0;
    let mut bits: u8 = 0;
    for &b in input {
        if b == b'=' {
            break;
        }
        if let Some(val) = b64_val(b) {
            buf = (buf << 6) | u32::from(val);
            bits += 6;
            if bits >= 8 {
                bits -= 8;
                out.push(((buf >> bits) & 0xFF) as u8);
            }
        }
    }
    out
}

fn decode_base64_header_payload(input: &str) -> Option<Vec<u8>> {
    if !input.is_ascii() {
        return None;
    }
    let padding_needed = (4 - input.len() % 4) % 4;
    let trailing_pad = input.len() - input.trim_end_matches('=').len() + padding_needed;
    let mut clean = String::with_capacity(input.len());
    for ch in input.chars() {
        if ch.is_ascii_alphanumeric() || matches!(ch, '+' | '/') {
            clean.push(ch);
        }
    }
    let clean_pad = (4 - clean.len() % 4) % 4;
    if clean_pad > trailing_pad {
        return None;
    }
    clean.push_str(&"=".repeat(clean_pad));
    Some(decode_base64_lenient(clean.as_bytes()))
}

fn hex_nibble(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn decode_quoted_printable(input: &[u8], header_mode: bool) -> Vec<u8> {
    let mut out = Vec::with_capacity(input.len());
    let mut i = 0;
    while i < input.len() {
        let b = input[i];
        if header_mode && b == b'_' {
            out.push(b' ');
            i += 1;
            continue;
        }
        if b == b'=' {
            if !header_mode {
                if i + 2 < input.len() && input[i + 1] == b'\r' && input[i + 2] == b'\n' {
                    i += 3;
                    continue;
                }
                if i + 1 < input.len() && input[i + 1] == b'\n' {
                    i += 2;
                    continue;
                }
            }
            if i + 2 < input.len()
                && let (Some(hi), Some(lo)) = (hex_nibble(input[i + 1]), hex_nibble(input[i + 2]))
            {
                out.push((hi << 4) | lo);
                i += 3;
                continue;
            }
        }
        out.push(b);
        i += 1;
    }
    out
}

/// Port of `_decode_header_text` (`sms_tool/providers/outlook_imap_client.py:84`).
/// Returns `None` when an encoded-word declares an exotic charset so Python stdlib
/// `email.header.decode_header` handles it identically.
pub fn _decode_header_text(value: String) -> Option<String> {
    if value.is_empty() {
        return Some(String::new());
    }
    if !value.contains("=?") {
        return Some(value.trim_matches(is_py_ws).to_string());
    }
    let mut out = String::with_capacity(value.len());
    let mut last_end = 0usize;
    let mut prev_was_encoded = false;
    let mut saw_any = false;

    for caps in rfc2047_word_re().captures_iter(&value) {
        let Some(full) = caps.get(0) else {
            continue;
        };
        let between = &value[last_end..full.start()];
        if !between.is_empty() {
            let only_lws = between
                .bytes()
                .all(|b| matches!(b, b' ' | b'\t' | b'\r' | b'\n'));
            if !(prev_was_encoded && only_lws) {
                let between_bytes = py_email_str_bytes(between);
                let converted = String::from_utf8_lossy(&between_bytes);
                out.push_str(&converted);
            }
        }
        let charset = caps.get(1).map_or("", |m| m.as_str());
        let enc = caps.get(2).map_or("", |m| m.as_str());
        let payload = caps.get(3).map_or("", |m| m.as_str());
        let decoded_bytes = if enc.eq_ignore_ascii_case("b") {
            match decode_base64_header_payload(payload) {
                Some(bytes) => bytes,
                None => return Some(value.trim_matches(is_py_ws).to_string()),
            }
        } else {
            decode_quoted_printable(&py_email_str_bytes(payload), true)
        };
        let normalized: String = charset
            .trim()
            .trim_matches('"')
            .trim_matches('\'')
            .chars()
            .map(|ch| {
                if ch.is_ascii_alphanumeric() {
                    ch.to_ascii_lowercase()
                } else if ch == '.' {
                    '.'
                } else {
                    '_'
                }
            })
            .collect();
        let text = decode_bytes_charset(&decoded_bytes, &normalized)
            .unwrap_or_else(|| String::from_utf8_lossy(&decoded_bytes).into_owned());
        out.push_str(&text);
        last_end = full.end();
        prev_was_encoded = true;
        saw_any = true;
    }
    if !saw_any {
        return Some(value.trim_matches(is_py_ws).to_string());
    }
    if last_end < value.len() {
        let tail_bytes = py_email_str_bytes(&value[last_end..]);
        let converted = String::from_utf8_lossy(&tail_bytes);
        out.push_str(&converted);
    }
    Some(out.trim_matches(is_py_ws).to_string())
}

/// Strip `<script ...>...</script>` and `<style ...>...</style>` in exact left-to-right
/// order matching Python's `re.sub(r"(?is)<(script|style).*?</\1>", " ", text)`.
fn strip_script_and_style(text: &str) -> String {
    let lower = text.to_ascii_lowercase();
    let bytes = lower.as_bytes();
    if !lower.contains("<script") && !lower.contains("<style") {
        return text.to_string();
    }
    let mut out = String::with_capacity(text.len());
    let mut pos = 0usize;
    while pos < bytes.len() {
        let next_script = lower[pos..].find("<script").map(|o| pos + o);
        let next_style = lower[pos..].find("<style").map(|o| pos + o);
        let (start, close_tag) = match (next_script, next_style) {
            (Some(a), Some(b)) if a <= b => (a, "</script>"),
            (Some(_), Some(b)) => (b, "</style>"),
            (Some(a), None) => (a, "</script>"),
            (None, Some(b)) => (b, "</style>"),
            (None, None) => {
                out.push_str(&text[pos..]);
                break;
            }
        };
        let search_from = start + if close_tag == "</script>" { 7 } else { 6 };
        if let Some(rel_end) = lower[search_from..].find(close_tag) {
            out.push_str(&text[pos..start]);
            out.push(' ');
            pos = search_from + rel_end + close_tag.len();
        } else {
            out.push_str(&text[pos..search_from]);
            pos = search_from;
        }
    }
    out
}

fn strip_imap_html(text: &str) -> String {
    let no_scripts = strip_script_and_style(text);
    let no_tags = tag_re().replace_all(&no_scripts, " ");
    html_unescape(&no_tags)
}

/// Port of IMAP folder selection inside `discover_imap_folders`
/// (`sms_tool/providers/outlook_imap_client.py:152`).
pub fn _select_imap_folders(raw_lines: Vec<String>, configured: Vec<String>) -> Vec<String> {
    let mut ordered: Vec<(String, String)> = Vec::with_capacity(raw_lines.len());
    let mut index_by_lower: HashMap<String, usize> = HashMap::with_capacity(raw_lines.len());
    let quoted = folder_quoted_re();
    let bare = folder_bare_re();

    for line in &raw_lines {
        let cap = quoted
            .captures(line)
            .or_else(|| bare.captures(line))
            .and_then(|c| c.get(1));
        if let Some(m) = cap {
            let name = m.as_str().trim_matches('"').to_string();
            let lower = name.to_lowercase();
            if let Some(&idx) = index_by_lower.get(&lower) {
                ordered[idx].1 = name;
            } else {
                let idx = ordered.len();
                index_by_lower.insert(lower.clone(), idx);
                ordered.push((lower, name));
            }
        }
    }

    let mut picked: Vec<String> = Vec::new();
    for candidate in &configured {
        let key = candidate.to_lowercase();
        if let Some(&idx) = index_by_lower.get(&key) {
            let real = &ordered[idx].1;
            if !real.is_empty() && !picked.iter().any(|p| p == real) {
                picked.push(real.clone());
            }
        }
    }
    for (lower, real) in &ordered {
        if (lower.contains("junk") || lower.contains("spam") || lower.contains("bulk"))
            && !picked.iter().any(|p| p == real)
        {
            picked.push(real.clone());
        }
    }
    if !picked.iter().any(|p| p == "INBOX") {
        picked.insert(0, "INBOX".to_string());
    }
    if picked.is_empty() {
        configured
    } else {
        picked
    }
}

/// Split raw RFC822 message into `(header_block, body_bytes)`.
fn split_header_body(raw: &[u8]) -> (&[u8], &[u8]) {
    let mut i = 0;
    let mut malformed: Option<usize> = None;
    while i < raw.len() {
        if raw[i] == b'\r' {
            if i + 3 < raw.len()
                && raw[i + 1] == b'\n'
                && raw[i + 2] == b'\r'
                && raw[i + 3] == b'\n'
            {
                if let Some(m) = malformed {
                    return (&raw[..m], &raw[m..]);
                }
                return (&raw[..i], &raw[i + 4..]);
            }
            if i + 1 < raw.len() && raw[i + 1] == b'\r' {
                if let Some(m) = malformed {
                    return (&raw[..m], &raw[m..]);
                }
                return (&raw[..i], &raw[i + 2..]);
            }
        } else if raw[i] == b'\n' && i + 1 < raw.len() && raw[i + 1] == b'\n' {
            if let Some(m) = malformed {
                return (&raw[..m], &raw[m..]);
            }
            return (&raw[..i], &raw[i + 2..]);
        }
        if malformed.is_none() && (i == 0 || raw[i - 1] == b'\n') {
            let line_start = i;
            let mut j = i;
            while j < raw.len() && raw[j] != b'\n' && raw[j] != b'\r' {
                j += 1;
            }
            let line = &raw[line_start..j];
            let continuation = line.first().is_some_and(|b| matches!(b, b' ' | b'\t'));
            let valid = if continuation {
                true
            } else if let Some(colon) = line.iter().position(|&b| b == b':') {
                colon > 0
                    && line[..colon]
                        .iter()
                        .all(|&b| (33..=126).contains(&b) && b != b':')
            } else {
                false
            };
            if !valid {
                malformed = Some(line_start);
            }
        }
        i += 1;
    }
    if let Some(m) = malformed {
        return (&raw[..m], &raw[m..]);
    }
    (raw, &[])
}

fn parse_headers(header_bytes: &[u8]) -> Vec<(String, String)> {
    let text = String::from_utf8_lossy(header_bytes);
    let mut headers: Vec<(String, String)> = Vec::new();
    for raw_line in text.split('\n') {
        let line = raw_line.strip_suffix('\r').unwrap_or(raw_line);
        if line.is_empty() {
            continue;
        }
        if line.starts_with(' ') || line.starts_with('\t') {
            if let Some((_, val)) = headers.last_mut() {
                val.push(' ');
                val.push_str(line.trim_start_matches([' ', '\t']));
            }
            continue;
        }
        if let Some((name, val)) = line.split_once(':') {
            let trimmed_name = name.trim();
            if !trimmed_name.is_empty() && !trimmed_name.contains(' ') {
                headers.push((
                    trimmed_name.to_string(),
                    val.trim_start_matches([' ', '\t']).to_string(),
                ));
            }
        }
    }
    headers
}

fn header_first<'a>(headers: &'a [(String, String)], target: &str) -> &'a str {
    for (k, v) in headers {
        if k.eq_ignore_ascii_case(target) {
            return v.as_str();
        }
    }
    ""
}

fn parse_content_type(ct_val: &str) -> (String, Option<String>, Option<String>) {
    if ct_val.trim().is_empty() {
        return ("text/plain".to_string(), None, None);
    }
    let mut segments = ct_val.split(';');
    let raw_mime = segments
        .next()
        .unwrap_or("text/plain")
        .trim()
        .to_ascii_lowercase();
    let mime = if raw_mime.matches('/').count() == 1 {
        raw_mime
    } else {
        "text/plain".to_string()
    };
    let mut charset: Option<String> = None;
    let mut boundary: Option<String> = None;
    for seg in segments {
        let trimmed = seg.trim();
        if let Some((k, v)) = trimmed.split_once('=') {
            let key = k.trim().to_ascii_lowercase();
            let raw_val = v.trim();
            let unmatched_quote = (raw_val.starts_with('"') && !raw_val.ends_with('"'))
                || (raw_val.starts_with('\'') && !raw_val.ends_with('\''));
            if unmatched_quote {
                continue;
            }
            let val = raw_val.trim_matches('"').trim_matches('\'').to_string();
            if key == "charset" && !val.is_empty() && val.is_ascii() {
                charset = Some(val);
            } else if key == "boundary" && !val.is_empty() {
                boundary = Some(val);
            }
        }
    }
    (mime, charset, boundary)
}

fn split_multipart_parts<'a>(body: &'a [u8], boundary: &str) -> Vec<&'a [u8]> {
    let delim = format!("--{boundary}");
    let delim_bytes = delim.as_bytes();
    let mut parts: Vec<&'a [u8]> = Vec::new();
    let mut pos = 0usize;
    let mut part_start: Option<usize> = None;

    while pos <= body.len() {
        let line_end = body[pos..]
            .iter()
            .position(|&b| b == b'\n')
            .map_or(body.len(), |off| pos + off);
        let line_raw = &body[pos..line_end];
        let line = line_raw.strip_suffix(b"\r").unwrap_or(line_raw);

        if let Some(after) = line.strip_prefix(delim_bytes) {
            let is_end = after.starts_with(b"--");
            let is_boundary =
                is_end || after.is_empty() || after.iter().all(|b| matches!(b, b' ' | b'\t'));
            if is_boundary {
                if let Some(start) = part_start {
                    let mut end = pos;
                    if end >= start + 2 && body[end - 2] == b'\r' && body[end - 1] == b'\n' {
                        end -= 2;
                    } else if end > start && body[end - 1] == b'\n' {
                        end -= 1;
                    }
                    parts.push(&body[start..end]);
                }
                if is_end {
                    break;
                }
                part_start = Some((line_end + 1).min(body.len()));
            }
        }
        if line_end == body.len() {
            break;
        }
        pos = line_end + 1;
    }
    parts
}

fn collect_mime_parts(raw: &[u8], depth: usize, out: &mut Vec<(bool, String)>) -> Option<()> {
    if depth > 8 {
        return None;
    }
    let (hdr_bytes, body) = split_header_body(raw);
    let headers = parse_headers(hdr_bytes);
    let (mime, charset, boundary) = parse_content_type(header_first(&headers, "Content-Type"));
    if mime.starts_with("multipart/") {
        let bnd = boundary?;
        for part in split_multipart_parts(body, &bnd) {
            collect_mime_parts(part, depth + 1, out)?;
        }
        return Some(());
    }
    if mime != "text/plain" && mime != "text/html" {
        return Some(());
    }
    if body.is_empty() {
        return Some(());
    }
    let cte = header_first(&headers, "Content-Transfer-Encoding")
        .trim()
        .to_ascii_lowercase();
    let decoded_bytes: Vec<u8> = match cte.as_str() {
        "base64" => decode_base64_lenient(body),
        "quoted-printable" => decode_quoted_printable(body, false),
        "" | "7bit" | "8bit" | "binary" => body.to_vec(),
        _ => body.to_vec(),
    };
    if decoded_bytes.is_empty() {
        return Some(());
    }
    let text = decode_bytes_charset(&decoded_bytes, charset.as_deref().unwrap_or("utf-8"))?;
    out.push((mime == "text/html", text));
    Some(())
}

/// Howard Hinnant civil-to-days conversion (days since 1970-01-01).
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let y = year - i64::from(month <= 2);
    let era = y.div_euclid(400);
    let yoe = (y - era * 400) as u64;
    let m = u64::from(month);
    let d = u64::from(day);
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + (doe as i64) - 719_468
}

fn parse_month(tok: &str) -> Option<u32> {
    match tok.to_ascii_lowercase().as_str() {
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

fn parse_tz_offset_seconds(tok: &str) -> Option<i64> {
    let t = tok.trim();
    if t.len() == 5 && (t.starts_with('+') || t.starts_with('-')) {
        let sign = if t.starts_with('-') { -1i64 } else { 1i64 };
        let hh: i64 = t[1..3].parse().ok()?;
        let mm: i64 = t[3..5].parse().ok()?;
        if hh <= 23 && mm <= 59 {
            return Some(sign * (hh * 3600 + mm * 60));
        }
        return None;
    }
    match t.to_ascii_uppercase().as_str() {
        "UTC" | "GMT" | "UT" | "Z" => Some(0),
        "EST" => Some(-5 * 3600),
        "EDT" => Some(-4 * 3600),
        "CST" => Some(-6 * 3600),
        "CDT" => Some(-5 * 3600),
        "MST" => Some(-7 * 3600),
        "MDT" => Some(-6 * 3600),
        "PST" => Some(-8 * 3600),
        "PDT" => Some(-7 * 3600),
        _ => None,
    }
}

fn parse_rfc2822_timestamp(raw: &str) -> Option<i64> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Some(0);
    }
    // Strip trailing comment like "(UTC)" if present.
    let no_comment = match trimmed.find('(') {
        Some(idx) => trimmed[..idx].trim(),
        None => trimmed,
    };
    let rest = match no_comment.split_once(',') {
        Some((_, after)) => after.trim(),
        None => no_comment,
    };
    let tokens: Vec<&str> = rest.split_whitespace().collect();
    if tokens.len() < 4 {
        return None;
    }
    let day: u32 = tokens[0].parse().ok()?;
    let month = parse_month(tokens[1])?;
    let mut year: i64 = tokens[2].parse().ok()?;
    if year < 100 {
        year += if year < 50 { 2000 } else { 1900 };
    }
    if !(1..=31).contains(&day) || !(1970..=2999).contains(&year) {
        return None;
    }
    let time_parts: Vec<&str> = tokens[3].split(':').collect();
    if time_parts.len() < 2 || time_parts.len() > 3 {
        return None;
    }
    let hour: i64 = time_parts[0].parse().ok()?;
    let minute: i64 = time_parts[1].parse().ok()?;
    let second: i64 = if time_parts.len() == 3 {
        time_parts[2].parse().ok()?
    } else {
        0
    };
    if !(0..=23).contains(&hour) || !(0..=59).contains(&minute) || !(0..=60).contains(&second) {
        return None;
    }
    let tz_offset = if tokens.len() >= 5 {
        parse_tz_offset_seconds(tokens[4])?
    } else {
        return None;
    };
    let days = days_from_civil(year, month, day);
    Some(days * 86_400 + hour * 3600 + minute * 60 + second - tz_offset)
}

/// Port of the RFC822 parsing core of `imap_message_to_graph_shape`
/// (`sms_tool/providers/outlook_imap_client.py:122`).
/// Returns `None` on exotic charsets or non-standard Date headers so Python's
/// stdlib `email` module handles them with 100% fidelity.
pub fn _parse_imap_rfc822(raw_bytes: Vec<u8>) -> Option<Value> {
    let (hdr_bytes, _) = split_header_body(&raw_bytes);
    let headers = parse_headers(hdr_bytes);
    let mut parts: Vec<(bool, String)> = Vec::new();
    collect_mime_parts(&raw_bytes, 0, &mut parts)?;

    let mut rendered_parts: Vec<String> = Vec::with_capacity(parts.len());
    for (is_html, text) in parts {
        if is_html {
            rendered_parts.push(strip_imap_html(&text));
        } else {
            rendered_parts.push(text);
        }
    }
    let body_text = rendered_parts.join("\n");

    let mut recipients: Vec<String> = Vec::new();
    let re_email = email_re();
    for hdr_name in [
        "To",
        "Cc",
        "Bcc",
        "Delivered-To",
        "X-Original-To",
        "X-Forwarded-To",
    ] {
        let val = header_first(&headers, hdr_name);
        if !val.is_empty() {
            for m in re_email.find_iter(val) {
                recipients.push(m.as_str().to_ascii_lowercase());
            }
        }
    }

    let subject_raw = header_first(&headers, "Subject");
    let subject = _decode_header_text(subject_raw.to_string())?;
    let from_raw = header_first(&headers, "From").to_string();
    let message_id = header_first(&headers, "Message-ID").to_string();
    let date_raw = header_first(&headers, "Date");
    let received_ts = parse_rfc2822_timestamp(date_raw)?;

    let headers_json: Vec<Value> = headers
        .into_iter()
        .map(|(k, v)| {
            let mut m = Map::new();
            m.insert("name".to_string(), Value::String(k));
            m.insert("value".to_string(), Value::String(v));
            Value::Object(m)
        })
        .collect();

    let mut out = Map::new();
    out.insert("body_text".to_string(), Value::String(body_text));
    out.insert(
        "recipients".to_string(),
        Value::Array(recipients.into_iter().map(Value::String).collect()),
    );
    out.insert("subject".to_string(), Value::String(subject));
    out.insert("from_raw".to_string(), Value::String(from_raw));
    out.insert("message_id".to_string(), Value::String(message_id));
    out.insert("received_ts".to_string(), Value::from(received_ts));
    out.insert("headers".to_string(), Value::Array(headers_json));
    Some(Value::Object(out))
}

/// Port of `_decode_rfc822_body` (`sms_tool/providers/cfworker_client.py:440`).
/// Returns `None` if a MIME part uses an unsupported charset so Python falls back.
pub fn decode_rfc822_body(raw: String) -> Result<Option<String>, String> {
    if raw.is_empty() || !rfc822_header_probe_re().is_match(&raw) {
        return Ok(Some(String::new()));
    }
    let raw_bytes = py_email_str_bytes(&raw);
    let mut parts: Vec<(bool, String)> = Vec::new();
    if collect_mime_parts(&raw_bytes, 0, &mut parts).is_none() {
        return Ok(None);
    }
    let mut plain_parts: Vec<String> = Vec::new();
    let mut html_parts: Vec<String> = Vec::new();
    for (is_html, content) in parts {
        if content.is_empty() {
            continue;
        }
        let cleaned = _display_text(Value::String(content))?;
        if !cleaned.is_empty() {
            if is_html {
                html_parts.push(cleaned);
            } else {
                plain_parts.push(cleaned);
            }
        }
    }
    let chosen = if !plain_parts.is_empty() {
        plain_parts
    } else {
        html_parts
    };
    Ok(Some(chosen.join("\n")))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn decodes_rfc2047_and_parses_multipart_html_message() {
        let subj =
            _decode_header_text("=?utf-8?B?WW91ciBDaGF0R1BUIGNvZGUgaXMgMTIzNDU2?=".to_string())
                .expect("b64");
        assert_eq!(subj, "Your ChatGPT code is 123456");

        let qp = _decode_header_text("=?utf-8?Q?Code:_=31=32=33?=".to_string()).expect("qp");
        assert_eq!(qp, "Code: 123");

        let raw = concat!(
            "From: OpenAI <noreply@tm.openai.com>\r\n",
            "To: target@hotmail.com\r\n",
            "Subject: =?utf-8?Q?Your_ChatGPT_code?=\r\n",
            "Date: Sat, 04 Jul 2026 11:00:00 +0800\r\n",
            "MIME-Version: 1.0\r\n",
            "Content-Type: multipart/alternative; boundary=\"bnd42\"\r\n",
            "\r\n",
            "--bnd42\r\n",
            "Content-Type: text/html; charset=\"utf-8\"\r\n",
            "Content-Transfer-Encoding: quoted-printable\r\n",
            "\r\n",
            "<html><style>.x{color:red}</style><body>Your code is <b>654321</b> &amp; valid</body></html>\r\n",
            "--bnd42--\r\n"
        );
        let parsed = _parse_imap_rfc822(raw.as_bytes().to_vec()).expect("parsed");
        let obj = parsed.as_object().expect("obj");
        assert_eq!(obj["subject"], "Your ChatGPT code");
        assert!(
            obj["body_text"]
                .as_str()
                .unwrap()
                .contains("654321  & valid")
        );
        assert!(!obj["body_text"].as_str().unwrap().contains("color:red"));
        assert_eq!(obj["recipients"], serde_json::json!(["target@hotmail.com"]));
        assert_eq!(obj["received_ts"], 1_783_134_000);

        let cf_body = decode_rfc822_body(raw.to_string())
            .expect("ok")
            .expect("some");
        assert!(cf_body.contains("654321"));

        let folders = _select_imap_folders(
            vec![
                "(\\HasNoChildren) \"/\" \"INBOX\"".to_string(),
                "(\\Junk) \"/\" \"Junk Email\"".to_string(),
                "(\\HasNoChildren) \"/\" \"Bulk Mail\"".to_string(),
            ],
            vec![
                "INBOX".to_string(),
                "Junk".to_string(),
                "Junk Email".to_string(),
            ],
        );
        assert_eq!(folders, vec!["INBOX", "Junk Email", "Bulk Mail"]);
    }
}
