//! Rust port of `safe_batch_id`, `account_ref`, `batch_counts`, `matrix_summary`,
//! and `sanitize_report_value` from `sms_tool/payment/batch_report.py`.

#![forbid(unsafe_code)]

use std::borrow::Cow;
use std::sync::OnceLock;

use sha2::{Digest, Sha256};
use sms_py_common::pytext::py_trim;
use sms_py_common::sanitize::{CompiledPolicy, compiled_policy as shared_compiled_policy};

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
        let dec_lower: Cow<'_, str> =
            if decision.bytes().any(|b| b.is_ascii_uppercase()) || !decision.is_ascii() {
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
        if ok && decision == "ready_with_qr" && (qr_path_or_present_or_url_present || url_has_momo)
        {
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
// Compiled sensitive policy for sanitize_report_value (delegates to sms-py-common)
// ---------------------------------------------------------------------------

pub struct CompiledReportPolicy {
    pub redacted: String,
    inner: &'static CompiledPolicy,
}

pub fn compiled_policy() -> Result<&'static CompiledReportPolicy, String> {
    static CACHE: OnceLock<Result<CompiledReportPolicy, String>> = OnceLock::new();
    CACHE
        .get_or_init(|| {
            let inner = shared_compiled_policy()?;
            Ok(CompiledReportPolicy {
                redacted: inner.redacted.clone(),
                inner,
            })
        })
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
        self.inner.is_canonical_key_sensitive(lowered, path)
    }

    pub fn sanitize_str<'a>(&self, text: &'a str) -> Cow<'a, str> {
        self.inner.sanitize_str_cow(text)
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
