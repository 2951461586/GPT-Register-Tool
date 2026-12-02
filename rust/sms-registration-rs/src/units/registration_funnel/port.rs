//! Pure-Rust accumulators and rounding helpers for `sms_tool/registration/funnel.py`.

#![forbid(unsafe_code)]

use std::collections::BTreeMap;

/// Exact match for Python `round(numerator / denominator, 4) if denominator else None`.
#[inline]
pub fn py_rate_4(numerator: i64, denominator: i64) -> Option<f64> {
    if denominator == 0 {
        return None;
    }
    let val = (numerator as f64) / (denominator as f64);
    Some(format!("{val:.4}").parse::<f64>().unwrap_or(0.0))
}

#[inline]
pub fn is_valid_proxy_source(s: &str) -> bool {
    matches!(
        s,
        "registration_affinity" | "operation_pool" | "explicit" | "direct"
    )
}

#[derive(Debug, Default)]
pub struct FunnelAccum {
    pub row_count: i64,
    pub registered: i64,
    pub by_class: BTreeMap<String, i64>,
    pub by_stage: BTreeMap<String, i64>,
    pub egress_checks: BTreeMap<String, i64>,
    pub fingerprint_checks: BTreeMap<String, i64>,
    pub device_checks: BTreeMap<String, i64>,
    pub edge_hits: i64,
    pub edge_unknown: i64,
    pub edge_rotations: i64,
    pub edge_rotate_failed: i64,
    pub dev_reused: i64,
    pub dev_fresh: i64,
    pub dev_unknown: i64,
    pub dev_seeded_by_email: i64,
}

impl FunnelAccum {
    #[inline]
    pub fn inc(map: &mut BTreeMap<String, i64>, key: &str, delta: i64) {
        if let Some(slot) = map.get_mut(key) {
            *slot += delta;
        } else {
            map.insert(key.to_string(), delta);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rate_rounding_matches_python() {
        assert_eq!(py_rate_4(1, 0), None);
        assert_eq!(py_rate_4(1, 4), Some(0.25));
        assert_eq!(py_rate_4(1, 3), Some(0.3333));
        assert_eq!(py_rate_4(2, 3), Some(0.6667));
        assert_eq!(py_rate_4(0, 5), Some(0.0));
    }
}
