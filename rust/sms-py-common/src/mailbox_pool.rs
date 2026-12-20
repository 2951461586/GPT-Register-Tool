//! Shared mailbox-pool line grammar used by both the desktop pool reader and the
//! mailbox-pool parsers (`sms_tool/mailbox/parsers.py`), so the two crates cannot
//! drift on line syntax or screening messages.

#![forbid(unsafe_code)]


#![forbid(unsafe_code)]

const KNOWN_EMAIL_DOMAINS: &[&str] = &[
    "hotmail.com",
    "outlook.com",
    "live.com",
    "msn.com",
    "gmail.com",
    "googlemail.com",
];

const PLACEHOLDER_MARKERS: &[&str] = &[
    "your_refresh",
    "your-refresh",
    "your_token",
    "your-token",
    "refresh_token_here",
    "refresh-token-here",
    "changeme",
    "change_me",
    "replace_me",
    "replaceme",
    "placeholder",
    "fill_me",
    "fillme",
    "dummy_token",
    "dummy-token",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedPoolLine {
    pub line_no: i64,
    pub raw_line: String,
    pub email: String,
    pub password: String,
    pub login_password: String,
    pub refresh_token: String,
    pub access_token: String,
    pub provider: String,
    pub order_no: String,
    pub token: String,
    pub client_id: String,
    pub client_secret: String,
    pub auth_mode: String,
    pub sender_name: String,
    pub purchase_id: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ParsedPasswordRow {
    pub email: String,
    pub password: String,
    pub provider: String,
    pub auth_mode: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PoolParseEvent {
    Plain {
        line_no: i64,
        message: String,
    },
    Reject {
        label: &'static str,
        provider: &'static str,
        line_no: i64,
        reason: String,
        measured: usize,
    },
    Warn {
        label: &'static str,
        provider: &'static str,
        line_no: i64,
        reason: String,
    },
}

#[inline]
fn is_py_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}' | '\u{0085}')
}

#[inline]
fn trim_py(s: &str) -> &str {
    s.trim_matches(is_py_space)
}

fn py_splitlines(text: &str) -> Vec<&str> {
    if text.is_empty() {
        return Vec::new();
    }
    let mut lines = Vec::new();
    let bytes = text.as_bytes();
    let mut start = 0usize;
    let mut i = 0usize;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'\n' {
            lines.push(&text[start..i]);
            i += 1;
            start = i;
        } else if b == b'\r' {
            lines.push(&text[start..i]);
            i += 1;
            if i < bytes.len() && bytes[i] == b'\n' {
                i += 1;
            }
            start = i;
        } else if matches!(b, 0x0b | 0x0c | 0x1c | 0x1d | 0x1e) {
            lines.push(&text[start..i]);
            i += 1;
            start = i;
        } else if b >= 0x80 {
            let ch = text[i..].chars().next().unwrap();
            let len = ch.len_utf8();
            if matches!(ch, '\u{0085}' | '\u{2028}' | '\u{2029}') {
                lines.push(&text[start..i]);
                i += len;
                start = i;
            } else {
                i += len;
            }
        } else {
            i += 1;
        }
    }
    if start < bytes.len() {
        lines.push(&text[start..]);
    }
    lines
}

fn matches_email_re(s: &str) -> bool {
    let Some((local, domain)) = s.split_once('@') else {
        return false;
    };
    if local.is_empty() || domain.len() < 3 || domain.contains('@') {
        return false;
    }
    if local.chars().any(is_py_space) || domain.chars().any(is_py_space) {
        return false;
    }
    let db = domain.as_bytes();
    (1..db.len() - 1).any(|idx| db[idx] == b'.')
}

fn looks_ms_client_id(value: &str) -> bool {
    let s = trim_py(value);
    let b = s.as_bytes();
    if b.len() != 36 {
        return false;
    }
    for (idx, &ch) in b.iter().enumerate() {
        if matches!(idx, 8 | 13 | 18 | 23) {
            if ch != b'-' {
                return false;
            }
        } else if !ch.is_ascii_hexdigit() {
            return false;
        }
    }
    true
}

fn split_chatai_client_refresh<'a>(p2: &'a str, p3: &'a str) -> (&'a str, &'a str) {
    let a = trim_py(p2);
    let b = trim_py(p3);
    if looks_ms_client_id(a) {
        return (a, b);
    }
    if looks_ms_client_id(b) {
        return (b, a);
    }
    (a, b)
}

fn normalize_mailbox_email(
    raw: &str,
    line_no: i64,
    events: &mut Vec<PoolParseEvent>,
) -> String {
    let value = trim_py(raw).trim_start_matches('\u{feff}');
    if let Some((local, suffix)) = value.split_once("@+") {
        let suffix_lower = suffix.to_lowercase();
        for &domain in KNOWN_EMAIL_DOMAINS {
            if suffix_lower.ends_with(domain) && suffix.len() > domain.len() {
                let alias_len = suffix.len() - domain.len();
                if suffix.is_char_boundary(alias_len) {
                    let alias = &suffix[..alias_len];
                    let repaired = format!("{local}+{alias}@{domain}");
                    if matches_email_re(&repaired) {
                        let lower = repaired.to_lowercase();
                        events.push(PoolParseEvent::Plain {
                            line_no,
                            message: format!(
                                "[!] Repaired malformed mailbox email: {value} -> {lower}"
                            ),
                        });
                        return lower;
                    }
                }
            }
        }
    }
    if matches_email_re(value)
        && let Some((_, domain)) = value.rsplit_once('@')
        && !domain.starts_with('+')
    {
        return value.to_lowercase();
    }
    String::new()
}

fn refresh_token_finding(value: &str, provider: &str) -> (&'static str, String) {
    let token = trim_py(value);
    if token.is_empty() {
        return ("", String::new());
    }
    let bytes = token.as_bytes();
    if bytes.len() >= 2
        && matches!(bytes[0], b'<' | b'[' | b'{')
        && matches!(bytes[bytes.len() - 1], b'>' | b']' | b'}')
    {
        return ("reject", "wrapped in template brackets".to_string());
    }
    let lowered = token.to_lowercase();
    for &marker in PLACEHOLDER_MARKERS {
        if lowered.contains(marker) {
            return ("reject", format!("contains placeholder marker '{marker}'"));
        }
    }
    let mut distinct: [Option<char>; 3] = [None, None, None];
    let mut distinct_count = 0usize;
    for ch in token.chars() {
        if !distinct[..distinct_count].contains(&Some(ch)) {
            if distinct_count == 2 {
                distinct_count = 3;
                break;
            }
            distinct[distinct_count] = Some(ch);
            distinct_count += 1;
        }
    }
    if distinct_count <= 2 {
        return ("reject", "repeated-character filler".to_string());
    }
    let provider_norm = trim_py(provider).to_lowercase();
    let floor = match provider_norm.as_str() {
        "microsoft" => 100usize,
        "google" => 40usize,
        _ => 20usize,
    };
    let token_len = token.chars().count();
    if token_len < floor {
        let label = if provider.is_empty() {
            "known"
        } else {
            provider
        };
        return (
            "warn",
            format!("length {token_len} is below the {label} floor of {floor}"),
        );
    }
    ("", String::new())
}

fn screen_refresh_token<'a>(
    value: &'a str,
    provider: &'static str,
    line_no: i64,
    label: &'static str,
    events: &mut Vec<PoolParseEvent>,
) -> Option<&'a str> {
    let (severity, reason) = refresh_token_finding(value, provider);
    if severity == "reject" {
        let measured = trim_py(value).chars().count();
        events.push(PoolParseEvent::Reject {
            label,
            provider,
            line_no,
            reason,
            measured,
        });
        return None;
    }
    if severity == "warn" {
        events.push(PoolParseEvent::Warn {
            label,
            provider,
            line_no,
            reason,
        });
    }
    Some(value)
}

fn starts_with_ascii_ci(s: &str, prefix: &str) -> bool {
    s.len() >= prefix.len()
        && s.is_char_boundary(prefix.len())
        && s[..prefix.len()].eq_ignore_ascii_case(prefix)
}

fn ends_with_ascii_ci(s: &str, suffix: &str) -> bool {
    s.len() >= suffix.len()
        && s.is_char_boundary(s.len() - suffix.len())
        && s[s.len() - suffix.len()..].eq_ignore_ascii_case(suffix)
}

fn valid_mailbox_url(value: &str) -> bool {
    let trimmed = trim_py(value);
    let rest = if starts_with_ascii_ci(trimmed, "http://") {
        &trimmed[7..]
    } else if starts_with_ascii_ci(trimmed, "https://") {
        &trimmed[8..]
    } else {
        return false;
    };
    let end = rest.find(['/', '?', '#']).unwrap_or(rest.len());
    let authority = &rest[..end];
    let hostport = match authority.rsplit_once('@') {
        Some((_, after)) => after,
        None => authority,
    };
    if let Some(after_bracket) = hostport.strip_prefix('[') {
        after_bracket.find(']').is_some_and(|close| close > 0)
    } else {
        let host = match hostport.split_once(':') {
            Some((h, _)) => h,
            None => hostport,
        };
        !host.is_empty()
    }
}

fn split_icloud_url_line(line: &str) -> Option<(String, String)> {
    let text = trim_py(line).trim_start_matches('\u{feff}');
    for delim in ["----", "---"] {
        if !text.contains(delim) {
            continue;
        }
        let mut iter = text.split(delim);
        let first = trim_py(iter.next()?);
        let second = trim_py(iter.next()?);
        if starts_with_ascii_ci(second, "http://") || starts_with_ascii_ci(second, "https://") {
            return Some((first.to_lowercase(), second.to_string()));
        }
    }
    None
}

fn is_icloud_url_line(line: &str) -> Option<(String, String)> {
    let (email, url) = split_icloud_url_line(line)?;
    if email.is_empty() || url.is_empty() {
        return None;
    }
    let (_, domain) = email.rsplit_once('@')?;
    let domain_lower = domain.to_lowercase();
    if matches!(domain_lower.as_str(), "icloud.com" | "me.com" | "mac.com")
        && valid_mailbox_url(&url)
    {
        Some((email, url))
    } else {
        None
    }
}

fn make_row(line_no: i64, raw_line: &str, email: String, provider: &str) -> ParsedPoolLine {
    ParsedPoolLine {
        line_no,
        raw_line: raw_line.to_string(),
        email,
        password: String::new(),
        login_password: String::new(),
        refresh_token: String::new(),
        access_token: String::new(),
        provider: provider.to_string(),
        order_no: String::new(),
        token: String::new(),
        client_id: String::new(),
        client_secret: String::new(),
        auth_mode: String::new(),
        sender_name: String::new(),
        purchase_id: String::new(),
    }
}

fn parse_one_pool_line(
    line_no: i64,
    raw_line: &str,
    line: &str,
    source_path: &str,
    events: &mut Vec<PoolParseEvent>,
) -> Option<ParsedPoolLine> {
    if starts_with_ascii_ci(line, "remail://") {
        let payload = match line.split_once("://") {
            Some((_, rest)) => trim_py(rest),
            None => line,
        };
        let parts: Vec<&str> = payload.splitn(4, "---").map(trim_py).collect();
        let email = normalize_mailbox_email(parts.first().copied().unwrap_or(""), line_no, events);
        let service_token = parts.get(1).copied().unwrap_or("");
        let order_no = parts.get(2).copied().unwrap_or("");
        let purchase_id = parts.get(3).copied().unwrap_or("");
        if email.is_empty() || service_token.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed ReMail mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let mut row = make_row(line_no, raw_line, email, "remail");
        row.token = service_token.to_string();
        row.order_no = order_no.to_string();
        row.purchase_id = purchase_id.to_string();
        return Some(row);
    }

    if starts_with_ascii_ci(line, "smailr://") {
        let payload = match line.split_once("://") {
            Some((_, rest)) => trim_py(rest),
            None => line,
        };
        let parts: Vec<&str> = payload.splitn(2, "---").map(trim_py).collect();
        let email = normalize_mailbox_email(parts.first().copied().unwrap_or(""), line_no, events);
        let mailbox_id = parts.get(1).copied().unwrap_or("");
        if email.is_empty() || mailbox_id.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed Smailr mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let mut row = make_row(line_no, raw_line, email, "smailr");
        row.token = mailbox_id.to_string();
        return Some(row);
    }

    if let Some((raw_email, url)) = is_icloud_url_line(line) {
        let email = normalize_mailbox_email(&raw_email, line_no, events);
        if email.is_empty() || url.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed iCloud OTP URL line {source_path}:{line_no}"),
            });
            return None;
        }
        let mut row = make_row(line_no, raw_line, email, "icloud_url");
        row.token = url;
        row.auth_mode = "otp_url".to_string();
        return Some(row);
    }

    if starts_with_ascii_ci(line, "cfworker://")
        || ends_with_ascii_ci(line, "@edu.liziai.cloud")
        || ends_with_ascii_ci(line, "@liziai.cloud")
    {
        let raw_email = match line.split_once("://") {
            Some((_, rest)) => trim_py(rest),
            None => line,
        };
        let email = normalize_mailbox_email(raw_email, line_no, events);
        if email.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed CFWorker email {source_path}:{line_no}"),
            });
            return None;
        }
        return Some(make_row(line_no, raw_line, email, "cfworker"));
    }

    if starts_with_ascii_ci(line, "gmail://") {
        let payload = match line.split_once("://") {
            Some((_, rest)) => trim_py(rest),
            None => line,
        };
        if payload.contains("----") {
            let parts: Vec<&str> = payload.split("----").map(trim_py).collect();
            let email =
                normalize_mailbox_email(parts.first().copied().unwrap_or(""), line_no, events);
            if email.is_empty() {
                events.push(PoolParseEvent::Plain {
                    line_no,
                    message: format!("[!] Skip malformed Gmail email {source_path}:{line_no}"),
                });
                return None;
            }
            if parts.len() >= 4 {
                let client_id = parts[1];
                let client_secret = parts[2];
                let refresh_token = parts[3];
                let access_token = parts.get(4).copied().unwrap_or("");
                if client_id.is_empty() || client_secret.is_empty() || refresh_token.is_empty() {
                    events.push(PoolParseEvent::Plain {
                        line_no,
                        message: format!(
                            "[!] Skip malformed Gmail OAuth mailbox line {source_path}:{line_no}"
                        ),
                    });
                    return None;
                }
                let refresh_token = screen_refresh_token(
                    refresh_token,
                    "google",
                    line_no,
                    "Gmail OAuth mailbox line",
                    events,
                )?;
                let mut row = make_row(line_no, raw_line, email, "gmail");
                row.refresh_token = refresh_token.to_string();
                row.access_token = access_token.to_string();
                row.token = client_id.to_string();
                row.client_id = client_id.to_string();
                row.client_secret = client_secret.to_string();
                row.auth_mode = "oauth_refresh".to_string();
                return Some(row);
            }
            if parts.len() == 3 {
                let login_password = parts[1];
                let app_password = parts[2];
                if app_password.is_empty() {
                    events.push(PoolParseEvent::Plain {
                        line_no,
                        message: format!(
                            "[!] Skip malformed Gmail app-password mailbox line {source_path}:{line_no}"
                        ),
                    });
                    return None;
                }
                let mut row = make_row(line_no, raw_line, email, "gmail");
                row.password = app_password.to_string();
                row.login_password = login_password.to_string();
                row.auth_mode = "app_password".to_string();
                return Some(row);
            }
            if parts.len() == 2 {
                let app_password = parts[1];
                if app_password.is_empty() {
                    events.push(PoolParseEvent::Plain {
                        line_no,
                        message: format!(
                            "[!] Skip malformed Gmail app-password mailbox line {source_path}:{line_no}"
                        ),
                    });
                    return None;
                }
                let mut row = make_row(line_no, raw_line, email, "gmail");
                row.password = app_password.to_string();
                row.auth_mode = "app_password".to_string();
                return Some(row);
            }
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed Gmail mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let parts: Vec<&str> = payload.split("---").map(trim_py).collect();
        if parts.len() < 2 {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed Gmail mailbox line {source_path}:{line_no}"),
            });
            return None;
        }
        let email = normalize_mailbox_email(parts[0], line_no, events);
        let app_password = parts[1];
        let sender_name = parts.get(2).copied().unwrap_or("");
        if email.is_empty() || app_password.is_empty() {
            if email.is_empty() {
                events.push(PoolParseEvent::Plain {
                    line_no,
                    message: format!("[!] Skip malformed Gmail email {source_path}:{line_no}"),
                });
            }
            return None;
        }
        let mut row = make_row(line_no, raw_line, email, "gmail");
        row.password = app_password.to_string();
        row.auth_mode = "app_password".to_string();
        row.sender_name = sender_name.to_string();
        return Some(row);
    }

    if line.contains("----") {
        let parts: Vec<&str> = line.splitn(4, "----").collect();
        if parts.len() < 4 {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed chatai line {source_path}:{line_no}"),
            });
            return None;
        }
        let email = normalize_mailbox_email(trim_py(parts[0]), line_no, events);
        let password = trim_py(parts[1]);
        let (client_id, refresh_token) = split_chatai_client_refresh(parts[2], parts[3]);
        if email.is_empty() || refresh_token.is_empty() {
            if email.is_empty() {
                events.push(PoolParseEvent::Plain {
                    line_no,
                    message: format!("[!] Skip malformed chatai email {source_path}:{line_no}"),
                });
            }
            return None;
        }
        let refresh_token =
            screen_refresh_token(refresh_token, "microsoft", line_no, "chatai line", events)?;
        let mut row = make_row(line_no, raw_line, email, "chatai");
        row.password = password.to_string();
        row.refresh_token = refresh_token.to_string();
        row.token = client_id.to_string();
        row.client_id = client_id.to_string();
        return Some(row);
    }

    let parts: Vec<&str> = line.splitn(5, "---").collect();
    if parts.len() < 3 {
        events.push(PoolParseEvent::Plain {
            line_no,
            message: format!("[!] Skip malformed mailbox line {source_path}:{line_no}"),
        });
        return None;
    }
    let email = normalize_mailbox_email(trim_py(parts[0]), line_no, events);
    let password = trim_py(parts[1]);
    let refresh_token = trim_py(parts[2]);
    let access_token = parts.get(3).map(|s| trim_py(s)).unwrap_or("");
    if email.is_empty() || refresh_token.is_empty() {
        if email.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed mailbox email {source_path}:{line_no}"),
            });
        }
        return None;
    }
    let refresh_token =
        screen_refresh_token(refresh_token, "microsoft", line_no, "mailbox line", events)?;
    let mut row = make_row(line_no, raw_line, email, "graph");
    row.password = password.to_string();
    row.refresh_token = refresh_token.to_string();
    row.access_token = access_token.to_string();
    Some(row)
}

/// Single-line mailbox pool parser matching `sms_tool/mailbox/parsers.py::parse_mailbox_pool_line`.
pub fn parse_mailbox_pool_line(
    line: &str,
    source_path: &str,
    line_no: i64,
) -> (Option<ParsedPoolLine>, Vec<PoolParseEvent>) {
    let mut events = Vec::new();
    let trimmed = trim_py(line).trim_start_matches('\u{feff}');
    if trimmed.is_empty() || trimmed.starts_with('#') {
        return (None, events);
    }
    let row = parse_one_pool_line(line_no, line, trimmed, source_path, &mut events);
    (row, events)
}

/// Whole-file mailbox pool parser matching `sms_tool/mailbox/parsers.py::_parse_mailbox_pool_text`.
pub fn _parse_mailbox_pool_text(
    text: &str,
    source_path: &str,
) -> (Vec<ParsedPoolLine>, Vec<PoolParseEvent>) {
    let raw_lines = py_splitlines(text);
    let mut rows = Vec::with_capacity(raw_lines.len());
    let mut events = Vec::new();
    for (idx, raw) in raw_lines.into_iter().enumerate() {
        let line_no = (idx + 1) as i64;
        let line = trim_py(raw).trim_start_matches('\u{feff}');
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        if let Some(row) = parse_one_pool_line(line_no, raw, line, source_path, &mut events) {
            rows.push(row);
        }
    }
    (rows, events)
}

/// Whole-file password mailbox parser matching `sms_tool/mailbox/parsers.py::_parse_mailbox_password_text`.
pub fn parse_mailbox_password_text(
    text: &str,
    source_path: &str,
) -> (Vec<ParsedPasswordRow>, Vec<PoolParseEvent>) {
    let raw_lines = py_splitlines(text);
    let mut rows = Vec::with_capacity(raw_lines.len());
    let mut events = Vec::new();
    for (idx, raw) in raw_lines.into_iter().enumerate() {
        let line_no = (idx + 1) as i64;
        let line = trim_py(raw).trim_start_matches('\u{feff}');
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let Some((raw_email, raw_password)) = line.split_once(':') else {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed mailbox line {source_path}:{line_no}"),
            });
            continue;
        };
        let email = normalize_mailbox_email(trim_py(raw_email), line_no, &mut events);
        if email.is_empty() {
            events.push(PoolParseEvent::Plain {
                line_no,
                message: format!("[!] Skip malformed mailbox email {source_path}:{line_no}"),
            });
            continue;
        }
        let password = trim_py(raw_password).to_string();
        let is_gmail = email.ends_with("@gmail.com") || email.ends_with("@googlemail.com");
        rows.push(ParsedPasswordRow {
            email,
            password,
            provider: if is_gmail { "gmail" } else { "graph" }.to_string(),
            auth_mode: if is_gmail { "app_password" } else { "" }.to_string(),
        });
    }
    (rows, events)
}

