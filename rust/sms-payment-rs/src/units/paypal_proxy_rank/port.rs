//! Rust port of `rank_stage_proxies_json` from `sms_tool/proxy/stage_health.py`.

#![forbid(unsafe_code)]

use std::collections::HashSet;

use serde_json::{Map, Value};
use sms_py_common::proxy::{normalize_proxy_str, stage_proxy_key_hex};
use sms_py_common::pytext::py_trim;

fn val_as_i64(opt: Option<&Value>) -> i64 {
    match opt {
        None | Some(Value::Null) | Some(Value::Bool(false)) => 0,
        Some(Value::Bool(true)) => 1,
        Some(Value::Number(n)) => n
            .as_i64()
            .or_else(|| n.as_u64().map(|u| u.min(i64::MAX as u64) as i64))
            .or_else(|| n.as_f64().map(|f| f.trunc() as i64))
            .unwrap_or(0),
        Some(Value::String(s)) => {
            let trimmed = py_trim(s);
            if trimmed.is_empty() {
                0
            } else {
                trimmed.parse::<i64>().unwrap_or(0)
            }
        }
        _ => 0,
    }
}

type ProxyScore = (i64, i64, i64, i64, i64, i64);

fn val_as_str(opt: Option<&Value>) -> &str {
    match opt {
        Some(Value::String(s)) => s.as_str(),
        _ => "",
    }
}

fn zero_status_from_record(
    record: &Map<String, Value>,
    country_upper: &str,
    now: i64,
    ttl_seconds: i64,
) -> &'static str {
    let checked_at = val_as_i64(record.get("zero_checked_at"));
    if checked_at == 0 {
        return "";
    }
    if ttl_seconds > 0 && now as i128 - checked_at as i128 > ttl_seconds as i128 {
        return "";
    }
    if val_as_str(record.get("zero_country")).to_uppercase() != country_upper {
        return "";
    }
    if matches!(record.get("zero_ok"), Some(Value::Bool(true))) {
        "ok"
    } else {
        "bad"
    }
}

/// Port of `rank_stage_proxies_json` (`sms_tool/proxy/stage_health.py`).
#[expect(
    clippy::too_many_arguments,
    reason = "matches Python rank_stage_proxies_json signature"
)]
pub fn rank_stage_proxies_json(
    state_json: String,
    stage: String,
    proxies: Vec<String>,
    country: Option<String>,
    checkout_proxy: Option<String>,
    now: Option<i64>,
    fail_skip_after: Option<i64>,
    fail_cooldown_seconds: Option<i64>,
    zero_cache_ttl_seconds: Option<i64>,
) -> Result<Vec<String>, String> {
    let country = country.unwrap_or_default();
    let checkout_proxy = checkout_proxy.unwrap_or_default();
    let now = now.unwrap_or(0);
    let fail_skip_after = fail_skip_after.unwrap_or(1);
    let fail_cooldown_seconds = fail_cooldown_seconds.unwrap_or(0);
    let zero_cache_ttl_seconds = zero_cache_ttl_seconds.unwrap_or(0);
    let mut seen: HashSet<String> = HashSet::with_capacity(proxies.len());
    let mut unique: Vec<String> = Vec::with_capacity(proxies.len());
    for item in &proxies {
        if py_trim(item).is_empty() {
            continue;
        }
        let norm = normalize_proxy_str(item, "http");
        if seen.insert(norm.clone()) {
            unique.push(norm);
        }
    }
    if unique.is_empty() {
        return Ok(Vec::new());
    }

    let parsed: Option<Value> = serde_json::from_str(&state_json).ok();
    let root = parsed.as_ref().and_then(Value::as_object);
    let stages = root
        .and_then(|r| r.get("stages"))
        .and_then(Value::as_object);
    let records = stages
        .and_then(|s| s.get(&stage))
        .and_then(Value::as_object);
    let checkout_records = stages
        .and_then(|s| s.get("checkout"))
        .and_then(Value::as_object);
    let pairs = root.and_then(|r| r.get("pairs")).and_then(Value::as_object);

    let skip_after = fail_skip_after.max(1);
    let cooldown_sec = fail_cooldown_seconds.max(0);
    let zero_ttl = zero_cache_ttl_seconds.max(0);
    let is_checkout = stage == "checkout";
    let checkout_key = if stage == "provider" && !checkout_proxy.is_empty() {
        Some(stage_proxy_key_hex(&checkout_proxy)?)
    } else {
        None
    };
    let country_upper = country.to_uppercase();

    let mut scored: Vec<(ProxyScore, String)> = Vec::with_capacity(unique.len());
    for proxy in unique {
        let pkey = stage_proxy_key_hex(&proxy)?;
        let record = records
            .and_then(|m| m.get(&pkey))
            .and_then(Value::as_object);
        let fail = record.map_or(0, |r| val_as_i64(r.get("fail")));
        let last_fail = record.map_or(0, |r| val_as_i64(r.get("last_fail")));
        let in_cooldown =
            cooldown_sec <= 0 || now as i128 - last_fail as i128 <= cooldown_sec as i128;
        if fail >= skip_after && last_fail != 0 && in_cooldown {
            continue;
        }
        let z_ok = if is_checkout {
            let z_status = checkout_records
                .and_then(|m| m.get(&pkey))
                .and_then(Value::as_object)
                .map_or("", |r| {
                    zero_status_from_record(r, &country_upper, now, zero_ttl)
                });
            if z_status == "bad" {
                continue;
            }
            i64::from(z_status == "ok")
        } else {
            0
        };

        let (pair_s, pair_last) = if let Some(ref ck) = checkout_key {
            let pair_key = format!("{ck}:{pkey}");
            let pair_rec = pairs
                .and_then(|m| m.get(&pair_key))
                .and_then(Value::as_object);
            (
                pair_rec.map_or(0, |r| val_as_i64(r.get("success"))),
                pair_rec.map_or(0, |r| val_as_i64(r.get("last_success"))),
            )
        } else {
            (0, 0)
        };
        let success = record.map_or(0, |r| val_as_i64(r.get("success")));
        let last_success = record.map_or(0, |r| val_as_i64(r.get("last_success")));
        scored.push((
            (pair_s, pair_last, z_ok, success, last_success, -fail),
            proxy,
        ));
    }

    scored.sort_by_key(|a| std::cmp::Reverse(a.0));
    Ok(scored.into_iter().map(|(_, p)| p).collect())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn skips_cooldown_and_bad_zero_checkout_and_ranks_by_pair_and_success() {
        let p_bad = "http://bad:secret@proxy.synth.invalid:1000".to_string();
        let p_good = "http://good:secret@proxy.synth.invalid:1000".to_string();
        let k_bad = stage_proxy_key_hex(&p_bad).unwrap();
        let k_good = stage_proxy_key_hex(&p_good).unwrap();
        let state = serde_json::json!({
            "stages": {
                "checkout": {
                    k_bad: {"fail": 2, "last_fail": 990, "zero_ok": false, "zero_country": "US", "zero_checked_at": 995},
                    k_good: {"success": 3, "fail": 0, "last_success": 998, "zero_ok": true, "zero_country": "US", "zero_checked_at": 995}
                }
            }
        })
        .to_string();
        let ranked = rank_stage_proxies_json(
            state,
            "checkout".into(),
            vec![p_bad, p_good.clone()],
            Some("us".into()),
            None,
            Some(1000),
            Some(2),
            Some(180),
            Some(1800),
        )
        .unwrap();
        assert_eq!(ranked, vec![p_good]);
    }
}
