//! Single compiled sensitive-policy redaction engine backed by `sensitive_policy.json`.
//!
//! Shared across `sms-kernel-rs::sanitize_text`, `sms-accounts-rs::desktop_read_batch`,
//! and `sms-payment-rs::batch_report_parse` so redaction rules and regex optimizations
//! live in one place with zero cross-crate drift.

#![forbid(unsafe_code)]

use std::borrow::Cow;
use std::collections::HashSet;
use std::sync::OnceLock;

use regex::bytes::{Regex as BytesRegex, RegexBuilder as BytesRegexBuilder};
use regex::{Regex, RegexBuilder};
use serde::Deserialize;
use serde_json::{Map, Value};

const POLICY_JSON: &str = include_str!("../../../sensitive_policy.json");

#[derive(Deserialize)]
struct RawPattern {
    #[serde(default)]
    pattern: String,
    #[serde(default)]
    replacement: String,
}

#[derive(Deserialize)]
struct RawPolicy {
    #[serde(default)]
    redacted_value: String,
    #[serde(default)]
    text_patterns: Vec<RawPattern>,
    #[serde(default)]
    log_text_patterns: Vec<RawPattern>,
    #[serde(default)]
    sensitive_keys: Vec<String>,
    #[serde(default)]
    safe_key_suffixes: Vec<String>,
    #[serde(default)]
    sensitive_key_fragments: Vec<String>,
    #[serde(default)]
    safe_key_paths: Vec<String>,
    #[serde(default)]
    sensitive_options: Vec<String>,
}

struct TextRule {
    re_unicode: Regex,
    re_ascii: BytesRegex,
    rep: String,
    required_byte: Option<u8>,
}

struct LogRule {
    re: Regex,
    rep: String,
    neg_lb: Option<Regex>,
    needs_at: bool,
}

pub struct CompiledPolicy {
    pub redacted: String,
    rules: Vec<TextRule>,
    log_rules: Vec<LogRule>,
    keys: HashSet<String>,
    safe_suffixes: Vec<String>,
    fragments: Vec<String>,
    safe_paths: Vec<String>,
    safe_path_suffixes: Vec<String>,
    options: HashSet<String>,
}

/// Return the process-wide compiled `sensitive_policy.json` engine.
pub fn compiled_policy() -> Result<&'static CompiledPolicy, String> {
    static CACHE: OnceLock<Result<CompiledPolicy, String>> = OnceLock::new();
    CACHE
        .get_or_init(build_policy)
        .as_ref()
        .map_err(Clone::clone)
}

/// Rewrite Python `\s` (includes `\x1c-\x1f`) into an equivalent Rust regex.
fn py_regex(pat: &str, ascii: bool) -> String {
    let ws_in_cls = if ascii {
        r"\t\n\x0b\x0c\r \x1c-\x1f"
    } else {
        r"\s\x1c-\x1f"
    };
    let ws_out_cls = if ascii {
        r"[\t\n\x0b\x0c\r \x1c-\x1f]"
    } else {
        r"[\s\x1c-\x1f]"
    };
    let (mut out, mut cls, mut esc) = (String::with_capacity(pat.len() + 24), false, false);
    if ascii {
        out.push_str("(?-u)");
    }
    for ch in pat.chars() {
        if esc {
            esc = false;
            if ch == 's' {
                out.push_str(if cls { ws_in_cls } else { ws_out_cls });
            } else {
                out.push('\\');
                out.push(ch);
            }
        } else if ch == '\\' {
            esc = true;
        } else {
            if ch == '[' {
                cls = true;
            } else if ch == ']' {
                cls = false;
            }
            out.push(ch);
        }
    }
    if esc {
        out.push('\\');
    }
    out
}

/// Split leading `[flags](?<![class])rest` so it runs on linear-time SIMD `regex`.
fn split_neg_lb(pat: &str) -> Option<(String, String)> {
    let mut flags = "";
    let mut rest = pat;
    if let Some(s) = pat.strip_prefix("(?")
        && let Some(e) = s.find(')')
        && !s[..e].starts_with('<')
    {
        flags = &pat[..e + 3];
        rest = &pat[e + 3..];
    }
    let after = rest.strip_prefix("(?<![")?;
    let bytes = after.as_bytes();
    let (mut i, mut esc) = (0, false);
    while i < bytes.len() {
        if esc {
            esc = false;
        } else if bytes[i] == b'\\' {
            esc = true;
        } else if bytes[i] == b']' && bytes.get(i + 1) == Some(&b')') {
            return Some((
                format!("{flags}[{}]", &after[..i]),
                format!("{flags}{}", &after[i + 2..]),
            ));
        }
        i += 1;
    }
    None
}

/// Find a mandatory top-level literal ASCII delimiter for sound O(n) pre-filtering.
fn mandatory_top_level_byte(pat: &str) -> Option<u8> {
    let bytes = pat.as_bytes();
    let (mut i, mut depth, mut in_cls, mut esc) = (0usize, 0usize, false, false);
    let mut best: Option<(u8, u8)> = None;
    while i < bytes.len() {
        let b = bytes[i];
        if esc {
            esc = false;
            i += 1;
            continue;
        }
        if b == b'\\' {
            esc = true;
            i += 1;
            continue;
        }
        if in_cls {
            if b == b']' {
                in_cls = false;
            }
            i += 1;
            continue;
        }
        match b {
            b'[' => in_cls = true,
            b'(' => depth += 1,
            b')' => depth = depth.saturating_sub(1),
            b'|' if depth == 0 => return None,
            _ if depth == 0 && matches!(b, b'@' | b'/' | b'-' | b'_' | b':') => {
                let next = bytes.get(i + 1).copied();
                if !matches!(next, Some(b'?' | b'*' | b'{')) {
                    let prio = match b {
                        b'@' => 5,
                        b'/' => 4,
                        b':' => 3,
                        b'_' => 2,
                        b'-' => 1,
                        _ => 0,
                    };
                    if best.is_none_or(|(p, _)| prio > p) {
                        best = Some((prio, b));
                    }
                }
            }
            _ => {}
        }
        i += 1;
    }
    best.map(|(_, b)| b)
}

fn compile_re(pat: &str) -> Result<Regex, String> {
    RegexBuilder::new(pat)
        .size_limit(16 * 1024 * 1024)
        .dfa_size_limit(16 * 1024 * 1024)
        .build()
        .map_err(|e| format!("ValueError: {e}"))
}

fn compile_ascii_re(pat: &str) -> Result<BytesRegex, String> {
    BytesRegexBuilder::new(pat)
        .unicode(false)
        .size_limit(16 * 1024 * 1024)
        .dfa_size_limit(16 * 1024 * 1024)
        .build()
        .map_err(|e| format!("ValueError: {e}"))
}

fn build_policy() -> Result<CompiledPolicy, String> {
    let raw: RawPolicy =
        serde_json::from_str(POLICY_JSON).map_err(|e| format!("ValueError: {e}"))?;
    let redacted = if raw.redacted_value.is_empty() {
        "[REDACTED]".into()
    } else {
        raw.redacted_value
    };
    let dollar = Regex::new(r"\$(\d+)").map_err(|e| format!("ValueError: {e}"))?;
    let norm = |rep: &str| {
        let s = if rep.is_empty() {
            redacted.as_str()
        } else {
            rep
        };
        dollar.replace_all(s, "$${$1}").into_owned()
    };

    let mut rules = Vec::with_capacity(raw.text_patterns.len());
    for item in &raw.text_patterns {
        let re_unicode = compile_re(&py_regex(&item.pattern, false))?;
        let re_ascii = compile_ascii_re(&py_regex(&item.pattern, true))?;
        let required_byte = mandatory_top_level_byte(&item.pattern);
        rules.push(TextRule {
            re_unicode,
            re_ascii,
            rep: norm(&item.replacement),
            required_byte,
        });
    }

    let mut log_rules = Vec::new();
    for item in &raw.log_text_patterns {
        if item.pattern.is_empty() {
            continue;
        }
        let compat = py_regex(&item.pattern, false);
        let rep = norm(&item.replacement);
        let needs_at = item.pattern.contains('@') && !item.pattern.contains("[@");
        if let Ok(re) = Regex::new(&compat) {
            log_rules.push(LogRule {
                re,
                rep,
                neg_lb: None,
                needs_at,
            });
        } else if let Some((lb, inner)) = split_neg_lb(&compat) {
            let re = Regex::new(&inner).map_err(|e| format!("ValueError: {e}"))?;
            let lb_re = Regex::new(&lb).map_err(|e| format!("ValueError: {e}"))?;
            log_rules.push(LogRule {
                re,
                rep,
                neg_lb: Some(lb_re),
                needs_at,
            });
        } else {
            return Err(format!(
                "ValueError: unsupported log pattern `{}`",
                item.pattern
            ));
        }
    }

    let safe_paths: Vec<String> = raw
        .safe_key_paths
        .into_iter()
        .map(|s| s.to_lowercase())
        .collect();
    let safe_path_suffixes: Vec<String> = safe_paths.iter().map(|s| format!(".{s}")).collect();

    Ok(CompiledPolicy {
        redacted,
        rules,
        log_rules,
        keys: raw
            .sensitive_keys
            .into_iter()
            .map(|s| s.to_lowercase())
            .collect(),
        safe_suffixes: raw.safe_key_suffixes,
        fragments: raw.sensitive_key_fragments,
        safe_paths,
        safe_path_suffixes,
        options: raw
            .sensitive_options
            .into_iter()
            .map(|s| s.to_lowercase())
            .collect(),
    })
}

fn apply_log_rule(text: &str, rule: &LogRule) -> Option<String> {
    if rule.needs_at && !text.contains('@') {
        return None;
    }
    let Some(lb_re) = &rule.neg_lb else {
        return match rule.re.replace_all(text, rule.rep.as_str()) {
            Cow::Borrowed(_) => None,
            Cow::Owned(s) => Some(s),
        };
    };
    let (mut out, mut last, mut pos, mut buf) = (String::new(), 0, 0, [0u8; 4]);
    while pos < text.len()
        && let Some(caps) = rule.re.captures_at(text, pos)
        && let Some(m) = caps.get(0)
    {
        let prev = text[..m.start()].chars().next_back();
        if prev.is_some_and(|c| lb_re.is_match(c.encode_utf8(&mut buf))) {
            let step = text[m.start()..].chars().next().map_or(1, char::len_utf8);
            pos = m.start() + step;
            continue;
        }
        if out.is_empty() {
            out.reserve(text.len());
        }
        out.push_str(&text[last..m.start()]);
        caps.expand(&rule.rep, &mut out);
        last = m.end();
        pos = m.end().max(m.start() + 1);
    }
    if last == 0 && out.is_empty() {
        return None;
    }
    out.push_str(&text[last..]);
    Some(out)
}

impl CompiledPolicy {
    /// Sanitize text using the ASCII SIMD fast-path when possible, returning a borrowed
    /// slice when unchanged.
    pub fn sanitize_str_cow<'a>(&self, text: &'a str) -> Cow<'a, str> {
        if text.is_empty() {
            return Cow::Borrowed(text);
        }
        let is_ascii = text.is_ascii();
        let mut cur: Cow<'a, str> = Cow::Borrowed(text);
        for rule in &self.rules {
            if let Some(byte) = rule.required_byte
                && !cur.as_bytes().contains(&byte)
            {
                continue;
            }
            if is_ascii {
                if let Cow::Owned(bytes) = rule
                    .re_ascii
                    .replace_all(cur.as_bytes(), rule.rep.as_bytes())
                    && let Ok(s) = String::from_utf8(bytes)
                {
                    cur = Cow::Owned(s);
                }
            } else if let Cow::Owned(r) = rule.re_unicode.replace_all(&cur, rule.rep.as_str()) {
                cur = Cow::Owned(r);
            }
        }
        cur
    }

    /// Sanitize an owned string in place (zero allocation when unchanged).
    pub fn sanitize_string(&self, text: String) -> String {
        match self.sanitize_str_cow(&text) {
            Cow::Borrowed(_) => text,
            Cow::Owned(s) => s,
        }
    }

    /// Sanitize log text (text patterns followed by log-only patterns like email masking).
    pub fn sanitize_log_string(&self, text: String) -> String {
        let mut cur = self.sanitize_string(text);
        if !cur.is_empty() {
            for rule in &self.log_rules {
                if let Some(r) = apply_log_rule(&cur, rule) {
                    cur = r;
                }
            }
        }
        cur
    }

    /// Check whether a lowered key at `cur_path` (already joined as `parent.lowered`) is sensitive.
    pub fn is_sensitive_key(&self, lowered: &str, cur_path: &str) -> bool {
        let exempt = !cur_path.is_empty()
            && self
                .safe_paths
                .iter()
                .zip(&self.safe_path_suffixes)
                .any(|(entry, dotted)| {
                    cur_path == entry.as_str() || cur_path.ends_with(dotted.as_str())
                });
        if exempt {
            return false;
        }
        if self.keys.contains(lowered) {
            return true;
        }
        if self
            .safe_suffixes
            .iter()
            .any(|s| lowered.ends_with(s.as_str()))
        {
            return false;
        }
        self.fragments.iter().any(|f| lowered.contains(f.as_str()))
    }

    /// Check whether a lowered key under parent `path` is sensitive (joins `path` + `.` + `lowered`).
    pub fn is_canonical_key_sensitive(&self, lowered: &str, path: &str) -> bool {
        let current_path: Cow<'_, str> = if path.is_empty() {
            Cow::Borrowed(lowered)
        } else {
            Cow::Owned(format!("{path}.{lowered}"))
        };
        self.is_sensitive_key(lowered, &current_path)
    }

    /// Check whether a CLI option name (already lowercased, e.g. `"--proxy"`) is sensitive.
    pub fn is_sensitive_option(&self, lowered: &str) -> bool {
        self.options.contains(lowered)
    }

    /// Recursively redact a JSON value tree (plain JSON without PyO3 marker wrappers).
    pub fn sanitize_json_value(&self, value: Value, key: &str, path: &str) -> Value {
        let lowered = key.to_lowercase();
        let cur_path: Cow<'_, str> = match (path.is_empty(), lowered.is_empty()) {
            (true, _) => Cow::Borrowed(&lowered),
            (false, true) => Cow::Owned(format!("{path}.")),
            (false, false) => Cow::Owned(format!("{path}.{lowered}")),
        };
        if self.is_sensitive_key(&lowered, &cur_path) {
            return match value {
                Value::Null => Value::Null,
                Value::String(ref s) if s.is_empty() => value,
                _ => Value::String(self.redacted.clone()),
            };
        }
        match value {
            Value::String(s) => Value::String(self.sanitize_string(s)),
            Value::Array(items) => Value::Array(
                items
                    .into_iter()
                    .map(|x| self.sanitize_json_value(x, "", path))
                    .collect(),
            ),
            Value::Object(map) => {
                let mut out = Map::with_capacity(map.len());
                for (k, v) in map {
                    let sv = self.sanitize_json_value(v, &k, &cur_path);
                    out.insert(k, sv);
                }
                Value::Object(out)
            }
            other => other,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn shared_policy_redacts_text_logs_and_json() {
        let policy = compiled_policy().expect("policy");
        assert_eq!(
            policy.sanitize_log_string("user.name@example.com http://a:p@ss@h:80".into()),
            "us***@example.com http://[REDACTED]@h:80"
        );
        assert_eq!(
            policy.sanitize_string("http://u:p\x1f@h:80 Bearer\x1ftok".into()),
            "http://u:p\x1f@h:80 Bearer\x1f[REDACTED]"
        );
        assert!(policy.is_canonical_key_sensitive("access_token", ""));
        assert!(!policy.is_canonical_key_sensitive("session_id", "proxy_affinity"));
        assert!(policy.is_canonical_key_sensitive("session_id", "other"));
        let val = policy.sanitize_json_value(
            json!({"access_token": "s", "token_count": 5, "proxy_affinity": {"session_id": "N1"}}),
            "",
            "",
        );
        assert_eq!(
            val,
            json!({"access_token": "[REDACTED]", "token_count": 5, "proxy_affinity": {"session_id": "N1"}})
        );
    }
}
