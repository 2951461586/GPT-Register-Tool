//! Rust port of `safe_batch_id`, `account_ref`, `batch_counts`, `matrix_summary`,
//! and `sanitize_report_value` from `sms_tool/payment/batch_report.py`.

#![forbid(unsafe_code)]

use std::borrow::Cow;
use std::collections::HashSet;
use std::sync::OnceLock;

use regex::{Regex, RegexSet};
use serde::Deserialize;
use sha2::{Digest, Sha256};

const POLICY_JSON: &str = include_str!("../../../../../sensitive_policy.json");

#[inline]
fn py_is_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}' | '\u{0085}')
}

#[inline]
fn py_trim(s: &str) -> &str {
    s.trim_matches(py_is_space)
}

pub fn safe_batch_id(value: Option<String>) -> Result<String, String> {
    let raw = value.unwrap_or_default();
    let trimmed = py_trim(&raw);
    let mut out = String::with_capacity(trimmed.len().min(80));
    let mut in_bad = false;
    for ch in trimmed.chars() {
        if ch.is_ascii_alphanumeric() || matches!(ch, '_' | '.' | '-') {
            out.push(ch);
            in_bad = false;
        } else if !in_bad {
            out.push('_');
            in_bad = true;
        }
        if out.len() >= 80 {
            break;
        }
    }
    Ok(out)
}

pub fn account_ref(email: Option<String>) -> Result<String, String> {
    let raw = email.unwrap_or_default();
    let trimmed = py_trim(&raw);
    let norm = if trimmed.is_ascii() {
        trimmed.to_ascii_lowercase()
    } else {
        trimmed.to_lowercase()
    };
    let digest = Sha256::digest(norm.as_bytes());
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(16);
    for &byte in &digest[..8] {
        out.push(HEX[(byte >> 4) as usize] as char);
        out.push(HEX[(byte & 0x0f) as usize] as char);
    }
    Ok(out)
}

// ---------------------------------------------------------------------------
// Single-pass batch counters
// ---------------------------------------------------------------------------

#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct BatchCounters {
    pub probed: i64,
    pub refreshed: i64,
    pub authenticated: i64,
    pub eligible: i64,
    pub capability_probed: i64,
    pub capability_unknown: i64,
    pub attempted: i64,
    pub completed: i64,
    pub trial_ineligible: i64,
    pub card_only: i64,
    pub approve_blocked: i64,
    pub link_ready: i64,
    pub qr_ready: i64,
    pub terminal: i64,
    pub failed: i64,
    pub cancelled: i64,
    pub unknown: i64,
    pub reconciliation_required: i64,
    pub timed_out: i64,
    pub retryable: i64,
}

impl BatchCounters {
    #[allow(clippy::too_many_arguments)]
    pub fn record_row(
        &mut self,
        probed: bool,
        refreshed: bool,
        authenticated: bool,
        eligible_is_true: bool,
        capability_probed: bool,
        classification_is_unknown: bool,
        attempted: bool,
        ok: bool,
        decision: &str,
        url_present_or_url: bool,
        qr_path_or_present_or_url_present: bool,
        url_has_momo: bool,
        auth_terminal: bool,
        terminal_state_lower: &str,
        reconciliation_is_true: bool,
        retryable_is_true: bool,
    ) {
        if probed {
            self.probed += 1;
        }
        if refreshed {
            self.refreshed += 1;
        }
        if authenticated {
            self.authenticated += 1;
        }
        if eligible_is_true {
            self.eligible += 1;
        }
        if capability_probed {
            self.capability_probed += 1;
            if classification_is_unknown {
                self.capability_unknown += 1;
            }
        }
        if attempted {
            self.attempted += 1;
            if ok {
                self.completed += 1;
            }
        }
        let dec_lower: Cow<'_, str> = if decision.bytes().any(|b| b.is_ascii_uppercase()) || !decision.is_ascii() {
            Cow::Owned(decision.to_lowercase())
        } else {
            Cow::Borrowed(decision)
        };
        if dec_lower.contains("trial_ineligible") {
            self.trial_ineligible += 1;
        }
        if dec_lower.contains("card_only") || dec_lower.contains("promo_nonzero") {
            self.card_only += 1;
        }
        if dec_lower.contains("approve") && !dec_lower.contains("ready") {
            self.approve_blocked += 1;
        }
        if ok && url_present_or_url {
            self.link_ready += 1;
        }
        if ok && decision == "ready_with_qr" && (qr_path_or_present_or_url_present || url_has_momo) {
            self.qr_ready += 1;
        }
        if auth_terminal {
            self.terminal += 1;
        }
        if !ok {
            self.failed += 1;
        }
        match terminal_state_lower {
            "cancelled" | "canceled" => self.cancelled += 1,
            "unknown" | "outcome_unknown" => self.unknown += 1,
            "timed_out" | "timeout" | "timeout_expired" => self.timed_out += 1,
            _ => {}
        }
        if reconciliation_is_true {
            self.reconciliation_required += 1;
        }
        if retryable_is_true {
            self.retryable += 1;
        }
    }
}

// ---------------------------------------------------------------------------
// Compiled sensitive policy for sanitize_report_value
// ---------------------------------------------------------------------------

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
    sensitive_keys: Vec<String>,
    #[serde(default)]
    safe_key_suffixes: Vec<String>,
    #[serde(default)]
    sensitive_key_fragments: Vec<String>,
    #[serde(default)]
    safe_key_paths: Vec<String>,
}

pub struct CompiledReportPolicy {
    pub redacted: String,
    set: RegexSet,
    rules: Vec<(Regex, String)>,
    keys: HashSet<String>,
    safe_suffixes: Vec<String>,
    fragments: Vec<String>,
    safe_paths: Vec<String>,
    safe_path_suffixes: Vec<String>,
}

fn py_regex(pat: &str) -> String {
    let (mut out, mut cls, mut esc) = (String::with_capacity(pat.len() + 16), false, false);
    for ch in pat.chars() {
        if esc {
            esc = false;
            if ch == 's' {
                out.push_str(if cls {
                    r"\s\x1c-\x1f"
                } else {
                    r"[\s\x1c-\x1f]"
                });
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

fn build_policy() -> Result<CompiledReportPolicy, String> {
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
    let mut pats = Vec::with_capacity(raw.text_patterns.len());
    let mut rules = Vec::with_capacity(raw.text_patterns.len());
    for item in &raw.text_patterns {
        let compat = py_regex(&item.pattern);
        let re = Regex::new(&compat).map_err(|e| format!("ValueError: {e}"))?;
        rules.push((re, norm(&item.replacement)));
        pats.push(compat);
    }
    let set = RegexSet::new(&pats).map_err(|e| format!("ValueError: {e}"))?;
    let safe_paths: Vec<String> = raw
        .safe_key_paths
        .into_iter()
        .map(|s| s.to_lowercase())
        .collect();
    let safe_path_suffixes: Vec<String> = safe_paths.iter().map(|s| format!(".{s}")).collect();
    Ok(CompiledReportPolicy {
        redacted,
        set,
        rules,
        keys: raw
            .sensitive_keys
            .into_iter()
            .map(|s| s.to_lowercase())
            .collect(),
        safe_suffixes: raw.safe_key_suffixes,
        fragments: raw.sensitive_key_fragments,
        safe_paths,
        safe_path_suffixes,
    })
}

pub fn compiled_policy() -> Result<&'static CompiledReportPolicy, String> {
    static CACHE: OnceLock<Result<CompiledReportPolicy, String>> = OnceLock::new();
    CACHE
        .get_or_init(build_policy)
        .as_ref()
        .map_err(Clone::clone)
}

impl CompiledReportPolicy {
    pub fn is_report_key_blocked(lowered: &str) -> bool {
        if matches!(
            lowered,
            "email" | "access_token" | "refresh_token" | "id_token" | "auth_context" | "password"
        ) {
            return true;
        }
        if lowered.contains("proxy") {
            return true;
        }
        if lowered.contains("token")
            && !matches!(
                lowered,
                "token_telemetry"
                    | "token_hash"
                    | "token_changed"
                    | "authorization_queued"
                    | "authorization_queue_id"
                    | "authorization_status"
            )
        {
            return true;
        }
        false
    }

    pub fn is_canonical_key_sensitive(&self, lowered: &str, path: &str) -> bool {
        let current_path: Cow<'_, str> = if path.is_empty() {
            Cow::Borrowed(lowered)
        } else {
            Cow::Owned(format!("{path}.{lowered}"))
        };
        let path_is_exempt = !current_path.is_empty()
            && self
                .safe_paths
                .iter()
                .zip(&self.safe_path_suffixes)
                .any(|(entry, dotted)| {
                    current_path.as_ref() == entry.as_str()
                        || current_path.ends_with(dotted.as_str())
                });
        if path_is_exempt {
            return false;
        }
        if self.keys.contains(lowered) {
            return true;
        }
        if self
            .safe_suffixes
            .iter()
            .any(|suffix| lowered.ends_with(suffix.as_str()))
        {
            return false;
        }
        self.fragments
            .iter()
            .any(|part| lowered.contains(part.as_str()))
    }

    pub fn sanitize_str<'a>(&self, text: &'a str) -> Cow<'a, str> {
        if text.is_empty() {
            return Cow::Borrowed(text);
        }
        let matches = self.set.matches(text);
        if !matches.matched_any() {
            return Cow::Borrowed(text);
        }
        let mut cur: Cow<'a, str> = Cow::Borrowed(text);
        for idx in matches.iter() {
            if let Some((re, rep)) = self.rules.get(idx)
                && let Cow::Owned(r) = re.replace_all(&cur, rep.as_str())
            {
                cur = Cow::Owned(r);
            }
        }
        cur
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn batch_report_helpers_match_python() {
        assert_eq!(
            safe_batch_id(Some("  batch 2026/11/28 #1  ".into())).unwrap(),
            "batch_2026_11_28_1"
        );
        assert_eq!(safe_batch_id(Some("a".repeat(120))).unwrap().len(), 80);
        assert_eq!(
            account_ref(Some("  USER@Example.com ".into())).unwrap(),
            account_ref(Some("user@example.com".into())).unwrap()
        );
        assert_eq!(account_ref(None).unwrap().len(), 16);
    }

    #[test]
    fn batch_counters_and_report_policy() {
        let mut c = BatchCounters::default();
        c.record_row(
            true,
            true,
            true,
            true,
            true,
            false,
            true,
            true,
            "ready_with_qr",
            true,
            false,
            true,
            false,
            "",
            false,
            false,
        );
        c.record_row(
            true,
            false,
            false,
            false,
            true,
            true,
            false,
            false,
            "card_only_full_price",
            false,
            false,
            false,
            true,
            "timed_out",
            true,
            true,
        );
        assert_eq!(c.probed, 2);
        assert_eq!(c.completed, 1);
        assert_eq!(c.qr_ready, 1);
        assert_eq!(c.card_only, 1);
        assert_eq!(c.capability_unknown, 1);
        assert_eq!(c.terminal, 1);
        assert_eq!(c.failed, 1);
        assert_eq!(c.timed_out, 1);
        assert_eq!(c.reconciliation_required, 1);
        assert_eq!(c.retryable, 1);

        let policy = compiled_policy().expect("policy");
        assert!(CompiledReportPolicy::is_report_key_blocked("access_token"));
        assert!(CompiledReportPolicy::is_report_key_blocked("stage_proxy"));
        assert!(!CompiledReportPolicy::is_report_key_blocked("token_hash"));
        assert_eq!(
            policy.sanitize_str("Bearer secret_123456").as_ref(),
            "Bearer [REDACTED]"
        );
    }
}
