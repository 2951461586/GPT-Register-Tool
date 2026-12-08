//! Rust Aho-Corasick port of `retry_decision_fields`
//! from `sms_tool/registration/policy.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use aho_corasick::AhoCorasick;
use serde::Deserialize;
use sms_py_common::pytext::error_text_from_value;

const MARKERS_JSON: &str = include_str!("../error_classification/markers.json");
const PASSWORD_CLAIMED_MARKER: &str = "password_claimed_unfinished";

#[derive(Deserialize)]
struct ClassSpec {
    code: String,
    markers: Vec<String>,
}

#[derive(Deserialize)]
struct AdviceSpec {
    code: String,
    text: String,
}

#[derive(Deserialize)]
struct RegistrySpec {
    classes: Vec<ClassSpec>,
    terminal_markers: Vec<String>,
    retryable_classes: Vec<String>,
    dead_end_markers: Vec<String>,
    advice: Vec<AdviceSpec>,
}

#[derive(Clone, Copy)]
struct PatternMeta {
    class_idx: usize,
    is_curl: bool,
    is_generic_net: bool,
}

struct PolicyEngine {
    codes: Vec<String>,
    internal_idx: usize,
    network_idx: usize,
    class_ac: AhoCorasick,
    metas: Vec<PatternMeta>,
    terminal_ac: AhoCorasick,
    retryable_classes: Vec<String>,
    dead_end_markers: Vec<String>,
    advice: Vec<(String, String)>,
}

fn engine() -> Result<&'static PolicyEngine, String> {
    static CELL: OnceLock<Result<PolicyEngine, String>> = OnceLock::new();
    CELL.get_or_init(|| {
        let spec: RegistrySpec = serde_json::from_str(MARKERS_JSON).map_err(|e| e.to_string())?;
        let mut codes = Vec::with_capacity(spec.classes.len());
        let mut patterns: Vec<String> = Vec::with_capacity(128);
        let mut metas: Vec<PatternMeta> = Vec::with_capacity(128);
        let mut internal_idx = usize::MAX;
        let mut network_idx = usize::MAX;
        for (class_idx, cls) in spec.classes.into_iter().enumerate() {
            let is_net = cls.code == "network";
            if cls.code == "internal" {
                internal_idx = class_idx;
            }
            if is_net {
                network_idx = class_idx;
            }
            codes.push(cls.code);
            for marker in cls.markers {
                let is_curl = is_net && marker.starts_with("curl:");
                let is_generic_net =
                    is_net && !marker.is_empty() && marker.chars().all(char::is_alphabetic);
                patterns.push(marker);
                metas.push(PatternMeta {
                    class_idx,
                    is_curl,
                    is_generic_net,
                });
            }
        }
        let class_ac = AhoCorasick::new(&patterns).map_err(|e| e.to_string())?;
        let terminal_ac = AhoCorasick::new(&spec.terminal_markers).map_err(|e| e.to_string())?;
        let advice = spec.advice.into_iter().map(|a| (a.code, a.text)).collect();
        Ok(PolicyEngine {
            codes,
            internal_idx,
            network_idx,
            class_ac,
            metas,
            terminal_ac,
            retryable_classes: spec.retryable_classes,
            dead_end_markers: spec.dead_end_markers,
            advice,
        })
    })
    .as_ref()
    .map_err(Clone::clone)
}

fn classify_text(eng: &PolicyEngine, text: &str) -> String {
    let mut class_hit: u32 = 0;
    let mut curl_match = false;
    let mut net_non_generic_hit = false;
    for mat in eng.class_ac.find_overlapping_iter(text) {
        let meta = eng.metas[mat.pattern().as_usize()];
        class_hit |= 1u32 << meta.class_idx;
        curl_match |= meta.is_curl;
        net_non_generic_hit |= meta.class_idx == eng.network_idx && !meta.is_generic_net;
    }
    let internal_match = eng.internal_idx < 32 && (class_hit & (1u32 << eng.internal_idx)) != 0;
    let mut generic_network_only = false;
    for (idx, code) in eng.codes.iter().enumerate() {
        if idx == eng.internal_idx {
            if internal_match && !curl_match {
                return code.clone();
            }
            continue;
        }
        if (class_hit & (1u32 << idx)) == 0 {
            continue;
        }
        if idx == eng.network_idx && !net_non_generic_hit {
            generic_network_only = true;
            continue;
        }
        return code.clone();
    }
    if generic_network_only {
        "network".to_string()
    } else {
        "unknown".to_string()
    }
}

pub(crate) fn retry_decision_tuple(
    value: serde_json::Value,
    failure_class: Option<String>,
) -> Result<(String, bool, bool, String, bool, String), String> {
    let failure_class = failure_class.unwrap_or_default();
    let eng = engine()?;
    let text = error_text_from_value(&value);
    let category = if failure_class.is_empty() {
        classify_text(eng, &text)
    } else {
        failure_class
    };
    let terminal = eng.terminal_ac.is_match(&text);
    let advice = eng
        .advice
        .iter()
        .find(|(code, _)| text.contains(code.as_str()))
        .map_or_else(String::new, |(_, msg)| msg.clone());
    let password_claimed = text.contains(PASSWORD_CLAIMED_MARKER);
    let is_retryable = eng.retryable_classes.iter().any(|c| c == &category);
    let attempt_retryable = is_retryable && !terminal && !password_claimed;

    let (future_batch_eligible, guard_action) = if password_claimed {
        (false, "dead_end")
    } else if text.contains("email_otp_send_stuck") {
        (true, "otp_pending")
    } else if eng
        .dead_end_markers
        .iter()
        .any(|m| m != PASSWORD_CLAIMED_MARKER && text.contains(m.as_str()))
    {
        (false, "dead_end")
    } else if terminal {
        let eligible = [
            "http_429",
            "registration_rate_limit",
            "mailbox_endpoint_unavailable",
        ]
        .iter()
        .any(|m| text.contains(m));
        (eligible, if eligible { "cooldown" } else { "none" })
    } else if matches!(category.as_str(), "network" | "auth_state" | "rate_limit")
        || (category == "mailbox"
            && ![
                "mailbox_auth_invalid",
                "mailbox_endpoint_unavailable",
                "remail_api_auth_invalid",
            ]
            .iter()
            .any(|m| text.contains(m)))
    {
        (true, "cooldown")
    } else {
        (false, "none")
    };

    let dropped = category == "account";
    Ok((
        category,
        attempt_retryable,
        future_batch_eligible,
        guard_action.to_string(),
        dropped,
        advice,
    ))
}

/// Port of `retry_decision_fields` (`sms_tool/registration/policy.py`).
pub fn retry_decision_fields(
    value: serde_json::Value,
    failure_class: Option<String>,
) -> Result<serde_json::Value, String> {
    let (category, attempt_retryable, future_batch_eligible, guard_action, dropped, advice) =
        retry_decision_tuple(value, failure_class)?;
    Ok(serde_json::json!({
        "$tuple": [category, attempt_retryable, future_batch_eligible, guard_action, dropped, advice]
    }))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn classifies_retry_decisions_and_claimed_passwords() {
        let (cls, retry, future, action, dropped, _) =
            retry_decision_tuple(json!("curl: (28) Operation timed out"), None).unwrap();
        assert_eq!(cls, "network");
        assert!(retry && future && !dropped);
        assert_eq!(action, "cooldown");

        let (cls2, retry2, future2, action2, _, _) = retry_decision_tuple(
            json!("curl: (28) timed out|password_claimed_unfinished"),
            None,
        )
        .unwrap();
        assert_eq!(cls2, "network");
        assert!(!retry2 && !future2);
        assert_eq!(action2, "dead_end");
    }
}
