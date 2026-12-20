//! Single-pass Rust extractor for Stripe capability evidence in
//! `sms_tool/payment/checkout_contract.py`.

#![forbid(unsafe_code)]

use std::collections::HashSet;

use serde_json::{Map, Value};
use sms_py_common::pytext::py_trim;

const WRAPPER_KEYS: &[&str] = &[
    "checkout_session",
    "checkoutSession",
    "session",
    "checkout",
    "data",
    "result",
    "payload",
    "response",
    "checkout_state",
    "checkoutState",
    "checkout_snapshot",
    "checkoutSnapshot",
];

const PAYABLE_AMOUNT_PATHS: &[&[&str]] = &[
    &["total_summary", "due"],
    &["invoice", "amount_due"],
    &["elements_options", "amount"],
    &["payment_intent", "amount"],
    &["amount_due"],
    &["checkout_amount_minor"],
    &["amount_total"],
    &["total", "due"],
    &["total", "total"],
];

const AMOUNT_OBSERVATION_PATHS: &[&[&str]] = &[
    &["total_summary", "due"],
    &["invoice", "amount_due"],
    &["amount_due"],
    &["amount_total"],
    &["total", "due"],
    &["total", "total"],
    &["total", "taxInclusive"],
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CapabilityEvidenceOut {
    pub amount_minor: Option<i64>,
    pub currency: String,
    pub currency_present: bool,
    pub payment_method_types: Vec<String>,
    pub ordered_payment_method_types: Vec<String>,
    pub custom_payment_methods: Vec<String>,
    pub offer_state: &'static str,
    pub discount_breakdown: (Option<i64>, Option<i64>, Option<i64>),
    pub amount_observations: Vec<(String, i64)>,
}

fn py_str_or_empty(v: &Value) -> String {
    match v {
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
        _ => String::new(),
    }
}

fn normalize_payment_method_token(value: &Value) -> String {
    let raw = py_str_or_empty(value);
    let trimmed = py_trim(&raw).to_lowercase();
    let token = trimmed.replace(['-', ' '], "_");
    match token.as_str() {
        "kakao" => "kakao_pay".to_string(),
        "card_payment" | "direct_card" => "card".to_string(),
        "go_pay" => "gopay".to_string(),
        "grab_pay" => "grabpay".to_string(),
        _ => token,
    }
}

fn is_valid_method_token(token: &str) -> bool {
    let b = token.as_bytes();
    if b.is_empty() || b.len() > 32 {
        return false;
    }
    if !b[0].is_ascii_lowercase() {
        return false;
    }
    if token.starts_with("cpmt_") {
        return false;
    }
    b[1..]
        .iter()
        .all(|&c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_')
}

fn collect_group_tokens(group: &Value, out: &mut Vec<String>) {
    let Value::Array(items) = group else {
        return;
    };
    for item in items {
        match item {
            Value::String(_) => {
                let tok = normalize_payment_method_token(item);
                if is_valid_method_token(&tok) {
                    out.push(tok);
                }
            }
            Value::Object(map) => {
                for key in ["type", "payment_method_type", "name", "id"] {
                    if let Some(cand) = map.get(key) {
                        let tok = normalize_payment_method_token(cand);
                        if is_valid_method_token(&tok) {
                            out.push(tok);
                            break;
                        }
                    }
                }
            }
            _ => {}
        }
    }
}

fn dedupe_vec(values: Vec<String>) -> Vec<String> {
    let mut out = Vec::with_capacity(values.len());
    let mut seen = HashSet::with_capacity(values.len());
    for v in values {
        if !v.is_empty() && seen.insert(v.clone()) {
            out.push(v);
        }
    }
    out
}

fn is_three_ascii_letters(s: &str) -> bool {
    s.len() == 3 && s.bytes().all(|b| b.is_ascii_alphabetic())
}

#[derive(Default)]
struct ScanAcc {
    pm_types: Vec<String>,
    pm_specs: Vec<String>,
    ordered: Vec<String>,
    custom: Vec<String>,
    currency_primary: Option<String>,
    currency_secondary: Option<String>,
}

fn walk_tree(value: &Value, depth: usize, acc: &mut ScanAcc) {
    if depth > 10 {
        return;
    }
    match value {
        Value::Object(map) => {
            for (key, item) in map {
                let klc = key.to_lowercase();
                match klc.as_str() {
                    "payment_method_types" => collect_group_tokens(item, &mut acc.pm_types),
                    "payment_method_specs" => collect_group_tokens(item, &mut acc.pm_specs),
                    "ordered_payment_method_types" => collect_group_tokens(item, &mut acc.ordered),
                    "custom_payment_methods" => collect_group_tokens(item, &mut acc.custom),
                    "currency" if acc.currency_primary.is_none() => {
                        if let Value::String(s) = item {
                            let t = py_trim(s);
                            if is_three_ascii_letters(t) {
                                acc.currency_primary = Some(t.to_ascii_uppercase());
                            }
                        }
                    }
                    "currency_code" if acc.currency_secondary.is_none() => {
                        if let Value::String(s) = item {
                            let t = py_trim(s);
                            if is_three_ascii_letters(t) {
                                acc.currency_secondary = Some(t.to_ascii_uppercase());
                            }
                        }
                    }
                    _ => {}
                }
                if matches!(item, Value::Object(_) | Value::Array(_)) {
                    walk_tree(item, depth + 1, acc);
                }
            }
        }
        Value::Array(arr) => {
            for item in arr {
                if matches!(item, Value::Object(_) | Value::Array(_)) {
                    walk_tree(item, depth + 1, acc);
                }
            }
        }
        _ => {}
    }
}

fn walk_wrapped_dicts<'a>(node: &'a Map<String, Value>, out: &mut Vec<&'a Map<String, Value>>) {
    out.push(node);
    for &key in WRAPPER_KEYS {
        if let Some(Value::Object(nested)) = node.get(key) {
            walk_wrapped_dicts(nested, out);
        }
    }
}

fn minor_units(value: &Value) -> Option<i64> {
    match value {
        Value::Null | Value::Bool(_) => None,
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                Some(i)
            } else if let Some(u) = n.as_u64() {
                i64::try_from(u).ok()
            } else {
                n.as_f64()
                    .filter(|f| f.is_finite())
                    .map(|f| f.round_ties_even() as i64)
            }
        }
        Value::String(s) => {
            let cleaned = py_trim(s).replace(',', "");
            let bytes = cleaned.as_bytes();
            if bytes.is_empty() {
                return None;
            }
            let start = if bytes[0] == b'-' { 1 } else { 0 };
            if start >= bytes.len() || !bytes[start..].iter().all(u8::is_ascii_digit) {
                return None;
            }
            cleaned.parse::<i64>().ok()
        }
        Value::Object(map) => {
            for key in ["amount", "value", "unit_amount", "amount_minor"] {
                if let Some(child) = map.get(key)
                    && let Some(parsed) = minor_units(child)
                {
                    return Some(parsed);
                }
            }
            None
        }
        Value::Array(_) => None,
    }
}

fn nested_amount(node: &Map<String, Value>, path: &[&str]) -> Option<i64> {
    let first = node.get(*path.first()?)?;
    let mut cur = first;
    for &key in &path[1..] {
        cur = cur.as_object()?.get(key)?;
    }
    minor_units(cur)
}

/// Single-pass extractor matching `StripeCapabilityEvidence.from_payload`.
pub fn extract_stripe_capability_evidence(
    payload: &Value,
    fallback_currency: &str,
) -> Result<CapabilityEvidenceOut, String> {
    // The Python original tolerates a non-object payload: every walker yields
    // nothing and the defaults come back (unknown_amount + the fallback
    // currency).  It used to raise here, which the 2026-12-20 recorded-case
    // expansion caught on `extract_stripe_capability_evidence(true)`.
    let empty = Map::new();
    let root: &Map<String, Value> = match payload {
        Value::Object(map) => map,
        _ => &empty,
    };
    let mut acc = ScanAcc::default();
    walk_tree(payload, 0, &mut acc);

    let mut standard_raw = acc.pm_types;
    standard_raw.extend(acc.pm_specs);
    let standard = dedupe_vec(standard_raw);
    let ordered = dedupe_vec(acc.ordered);
    let custom = dedupe_vec(acc.custom);
    let mut all_methods = Vec::with_capacity(standard.len() + ordered.len() + custom.len());
    all_methods.extend(standard);
    all_methods.extend(ordered.iter().cloned());
    all_methods.extend(custom.iter().cloned());
    let payment_method_types = dedupe_vec(all_methods);

    let raw_currency = acc
        .currency_primary
        .or(acc.currency_secondary)
        .unwrap_or_default();
    let currency_present = !raw_currency.is_empty();
    let currency = if currency_present {
        raw_currency
    } else {
        fallback_currency.to_uppercase()
    };

    let mut wrapped: Vec<&Map<String, Value>> = Vec::with_capacity(4);
    walk_wrapped_dicts(root, &mut wrapped);

    let mut amount_minor: Option<i64> = None;
    'payable: for node in &wrapped {
        for path in PAYABLE_AMOUNT_PATHS {
            if let Some(amt) = nested_amount(node, path) {
                amount_minor = Some(amt);
                break 'payable;
            }
        }
    }

    let mut subtotal: Option<i64> = None;
    let mut discount: Option<i64> = None;
    let mut total: Option<i64> = None;
    for node in &wrapped {
        if let Some(Value::Object(block)) = node.get("total") {
            if subtotal.is_none()
                && let Some(v) = block.get("subtotal")
            {
                subtotal = minor_units(v);
            }
            if discount.is_none()
                && let Some(v) = block.get("discount")
            {
                discount = minor_units(v);
            }
            if total.is_none()
                && let Some(v) = block.get("total")
            {
                total = minor_units(v);
            }
        }
    }

    let mut observations: Vec<(String, i64)> = Vec::new();
    let mut obs_seen: HashSet<(String, i64)> = HashSet::new();
    for node in &wrapped {
        for path in AMOUNT_OBSERVATION_PATHS {
            if let Some(amt) = nested_amount(node, path) {
                let key = (path.join("."), amt);
                if obs_seen.insert(key.clone()) {
                    observations.push(key);
                }
            }
        }
    }

    let discounted = subtotal.is_some_and(|s| s > 0) && discount.is_some_and(|d| d > 0);
    let offer_state = match amount_minor {
        Some(0) if discounted => "discounted_zero_due",
        Some(0) => "zero_due",
        Some(_) => "nonzero_due",
        None => "unknown_amount",
    };

    Ok(CapabilityEvidenceOut {
        amount_minor,
        currency,
        currency_present,
        payment_method_types,
        ordered_payment_method_types: ordered,
        custom_payment_methods: custom,
        offer_state,
        discount_breakdown: (subtotal, discount, total),
        amount_observations: observations,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn extracts_methods_currency_discount_and_observations_in_one_pass() {
        let payload = json!({
            "currency": "eur",
            "payment_method_types": ["card", "kakao"],
            "ordered_payment_method_types": ["paypal", "card"],
            "custom_payment_methods": [{"id": "cpmt_123"}, {"type": "go-pay"}],
            "total_summary": {"due": 0},
            "total": {"subtotal": 2000, "discount": 2000, "total": 0}
        });
        let ev = extract_stripe_capability_evidence(&payload, "USD").expect("ok");
        assert_eq!(ev.amount_minor, Some(0));
        assert_eq!(ev.currency, "EUR");
        assert!(ev.currency_present);
        assert_eq!(
            ev.payment_method_types,
            vec!["card", "kakao_pay", "paypal", "gopay"]
        );
        assert_eq!(ev.offer_state, "discounted_zero_due");
        assert_eq!(ev.discount_breakdown, (Some(2000), Some(2000), Some(0)));
        assert_eq!(
            ev.amount_observations,
            vec![
                ("total_summary.due".to_string(), 0),
                ("total.total".to_string(), 0),
            ]
        );
    }
}
