//! Rust port of `accounts/check` and `check_coupon` payload parsers from
//! `sms_tool/accounts/account_promotion.py`.

#![forbid(unsafe_code)]

use serde_json::{Map, Value, json};

fn is_uuid(text: &str) -> bool {
    let bytes = text.as_bytes();
    if bytes.len() != 36 {
        return false;
    }
    for (idx, &b) in bytes.iter().enumerate() {
        if matches!(idx, 8 | 13 | 18 | 23) {
            if b != b'-' {
                return false;
            }
        } else if !b.is_ascii_hexdigit() {
            return false;
        }
    }
    true
}

fn py_truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Number(n)) => n.as_f64() != Some(0.0),
        Some(Value::String(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

fn py_str_or_empty(v: Option<&Value>) -> String {
    if !py_truthy(v) {
        return String::new();
    }
    // INFALLIBLE: py_truthy(Some(v)) is true here, so the option cannot be None
    match v.expect("truthy value") {
        Value::Bool(true) => "True".to_string(),
        Value::String(s) => s.clone(),
        Value::Number(n) => n.to_string(),
        other => other.to_string(),
    }
}

fn py_or<'a>(candidates: &[Option<&'a Value>]) -> Option<&'a Value> {
    for item in candidates {
        if py_truthy(*item) {
            return *item;
        }
    }
    None
}

fn accounts_mapping(body: &Value) -> Option<&Map<String, Value>> {
    let obj = body.as_object()?;
    if let Some(accounts) = obj.get("accounts").and_then(Value::as_object) {
        return Some(accounts);
    }
    if let Some(accounts) = obj
        .get("data")
        .and_then(Value::as_object)
        .and_then(|d| d.get("accounts"))
        .and_then(Value::as_object)
    {
        return Some(accounts);
    }
    None
}

pub fn extract_personal_account_id_map(
    accounts: &Map<String, Value>,
    fallback_account_id: &str,
) -> String {
    let mut unique: Vec<(String, &Map<String, Value>)> = Vec::new();
    let mut has_structure_field = false;
    for (key, value) in accounts {
        let Some(val_obj) = value.as_object() else {
            continue;
        };
        let account = val_obj
            .get("account")
            .and_then(Value::as_object)
            .unwrap_or(val_obj);
        if !py_str_or_empty(account.get("structure")).trim().is_empty() {
            has_structure_field = true;
        }
        let raw_key = key.trim();
        let aid_val = py_or(&[account.get("account_id"), account.get("id")]);
        let aid_owned = if let Some(found) = aid_val {
            py_str_or_empty(Some(found))
        } else if is_uuid(raw_key) {
            raw_key.to_string()
        } else {
            String::new()
        };
        let aid = aid_owned.trim();
        if aid.is_empty() || aid == "default" {
            continue;
        }
        if let Some(existing) = unique.iter_mut().find(|(k, _)| k == aid) {
            existing.1 = account;
        } else {
            unique.push((aid.to_string(), account));
        }
    }
    for (aid, account) in &unique {
        if py_str_or_empty(account.get("structure"))
            .trim()
            .eq_ignore_ascii_case("personal")
        {
            return aid.clone();
        }
    }
    if has_structure_field {
        return String::new();
    }
    if let Some((first_aid, _)) = unique.first() {
        return first_aid.clone();
    }
    let fallback = fallback_account_id.trim();
    if fallback == "default" {
        String::new()
    } else {
        fallback.to_string()
    }
}

pub fn extract_personal_account_id(
    accounts: Value,
    fallback_account_id: Option<String>,
) -> Result<String, String> {
    let Value::Object(map) = accounts else {
        // Python's fallback iterates ``accounts.items()`` and raises
        // AttributeError for any non-mapping; mirror the class and message so
        // recorded parity holds for non-dict inputs too.
        let ty = match &accounts {
            Value::Null => "NoneType",
            Value::Bool(_) => "bool",
            Value::String(_) => "str",
            Value::Array(_) => "list",
            Value::Number(n) if n.is_f64() && n.as_i64().is_none() && n.as_u64().is_none() => "float",
            Value::Number(_) => "int",
            Value::Object(_) => unreachable!(),
        };
        return Err(format!("AttributeError: '{ty}' object has no attribute 'items'"));
    };
    Ok(extract_personal_account_id_map(
        &map,
        fallback_account_id.as_deref().unwrap_or(""),
    ))
}

pub fn parse_accounts_check(body: Value, account_id: Option<String>) -> Result<Value, String> {
    let Some(accounts) = accounts_mapping(&body) else {
        return Ok(json!({"ok": false, "error": "accounts_check_missing_accounts"}));
    };
    let aid_arg = account_id.as_deref().unwrap_or("");
    let personal_account_id = extract_personal_account_id_map(accounts, aid_arg);
    let item = if !aid_arg.is_empty()
        && let Some(found) = accounts.get(aid_arg).and_then(Value::as_object)
    {
        Some(found)
    } else if let Some(def_obj) = accounts.get("default").and_then(Value::as_object) {
        Some(def_obj)
    } else {
        accounts
            .iter()
            .find_map(|(k, v)| if k != "default" { v.as_object() } else { None })
    };
    let Some(item) = item else {
        return Ok(json!({"ok": false, "error": "accounts_check_no_entry"}));
    };

    let empty_map = Map::new();
    let account = match item.get("account") {
        None | Some(Value::Null) => &empty_map,
        Some(Value::Object(m)) => m,
        Some(_) => return Err("TypeError: item.account must be a dict or None".to_string()),
    };
    let entitlement = match item.get("entitlement") {
        None | Some(Value::Null) => &empty_map,
        Some(Value::Object(m)) => m,
        Some(_) => return Err("TypeError: item.entitlement must be a dict or None".to_string()),
    };
    let promo_opt = item
        .get("eligible_promo_campaigns")
        .and_then(Value::as_object);
    let plus_campaign_val = promo_opt.and_then(|p| p.get("plus"));
    let plus_campaign = match plus_campaign_val {
        None | Some(Value::Null) => None,
        Some(Value::Object(m)) => Some(m),
        Some(_) => return Err("TypeError: plus campaign must be a dict or None".to_string()),
    };
    let plus_meta = match plus_campaign.and_then(|c| c.get("metadata")) {
        None | Some(Value::Null) => &empty_map,
        Some(Value::Object(m)) => m,
        Some(_) => return Err("TypeError: plus metadata must be a dict or None".to_string()),
    };
    let discount = match plus_meta.get("discount") {
        None | Some(Value::Null) => &empty_map,
        Some(Value::Object(m)) => m,
        Some(_) => return Err("TypeError: discount must be a dict or None".to_string()),
    };
    let duration = match plus_meta.get("duration") {
        None | Some(Value::Null) => &empty_map,
        Some(Value::Object(m)) => m,
        Some(_) => return Err("TypeError: duration must be a dict or None".to_string()),
    };

    let plan_type = py_str_or_empty(account.get("plan_type")).trim().to_string();
    let subscription_plan = py_str_or_empty(entitlement.get("subscription_plan"))
        .trim()
        .to_string();
    let has_active = py_truthy(entitlement.get("has_active_subscription"));
    let is_free = plan_type.eq_ignore_ascii_case("free")
        || subscription_plan.eq_ignore_ascii_case("chatgptfreeplan");
    let plus_trial_eligible = is_free && py_truthy(plus_campaign_val);

    let mut promo_campaigns = Map::new();
    if is_free && let Some(promo_map) = promo_opt {
        for (k, v) in promo_map {
            if v.is_object() {
                promo_campaigns.insert(k.clone(), v.clone());
            }
        }
    }

    let offers_arr = match item.get("eligible_offers") {
        None | Some(Value::Null) => None,
        Some(Value::Object(m)) => match m.get("offers") {
            None | Some(Value::Null) => None,
            Some(Value::Array(arr)) => Some(arr),
            Some(_) => None,
        },
        Some(_) => return Err("TypeError: eligible_offers must be a dict or None".to_string()),
    };
    let mut eligible_offer_ids: Vec<Value> = Vec::new();
    if let Some(arr) = offers_arr {
        for offer in arr {
            if let Value::Object(o) = offer
                && let Some(id_val) = o.get("id")
                && py_truthy(Some(id_val))
            {
                eligible_offer_ids.push(id_val.clone());
            }
        }
    }

    let mut out = Map::new();
    out.insert("ok".into(), Value::Bool(true));
    out.insert(
        "personal_account_id".into(),
        Value::String(personal_account_id),
    );
    out.insert("current_plan_type".into(), Value::String(plan_type));
    out.insert("subscription_plan".into(), Value::String(subscription_plan));
    out.insert("has_active_subscription".into(), Value::Bool(has_active));
    out.insert(
        "is_active_subscription_gratis".into(),
        Value::Bool(py_truthy(entitlement.get("is_active_subscription_gratis"))),
    );
    out.insert(
        "expires_at".into(),
        entitlement
            .get("expires_at")
            .cloned()
            .unwrap_or(Value::Null),
    );
    out.insert(
        "plus_trial_eligible".into(),
        Value::Bool(plus_trial_eligible),
    );
    out.insert(
        "plus_trial_campaign_id".into(),
        plus_campaign
            .and_then(|c| c.get("id"))
            .cloned()
            .unwrap_or(Value::Null),
    );
    out.insert(
        "plus_trial_title".into(),
        plus_meta.get("title").cloned().unwrap_or(Value::Null),
    );
    out.insert(
        "plus_trial_summary".into(),
        plus_meta.get("summary").cloned().unwrap_or(Value::Null),
    );
    out.insert(
        "plus_trial_promotion_type_label".into(),
        plus_meta
            .get("promotion_type_label")
            .cloned()
            .unwrap_or(Value::Null),
    );
    out.insert(
        "plus_trial_discount_percentage".into(),
        discount.get("percentage").cloned().unwrap_or(Value::Null),
    );
    out.insert(
        "plus_trial_duration_num_periods".into(),
        duration.get("num_periods").cloned().unwrap_or(Value::Null),
    );
    out.insert(
        "plus_trial_duration_period".into(),
        duration.get("period").cloned().unwrap_or(Value::Null),
    );
    out.insert(
        "eligible_promo_campaigns".into(),
        Value::Object(promo_campaigns),
    );
    out.insert(
        "eligible_offer_ids".into(),
        Value::Array(eligible_offer_ids),
    );
    Ok(Value::Object(out))
}

pub fn parse_coupon_check(body: Value) -> Result<Value, String> {
    let empty_map = Map::new();
    let payload = body.as_object().unwrap_or(&empty_map);
    let redemption = payload
        .get("redemption")
        .and_then(Value::as_object)
        .unwrap_or(&empty_map);
    let state_val = py_or(&[payload.get("state"), payload.get("status")]);
    let state = py_str_or_empty(state_val).trim().to_lowercase();
    let redeemed_at_val = py_or(&[
        redemption.get("user_redeemed_at"),
        redemption.get("redeemed_at"),
        redemption.get("workspace_redeemed_at"),
    ]);
    let mut out = Map::new();
    out.insert(
        "coupon".into(),
        Value::String(py_str_or_empty(payload.get("coupon")).trim().to_string()),
    );
    out.insert("coupon_state".into(), Value::String(state.clone()));
    out.insert(
        "coupon_redeemed".into(),
        Value::Bool(py_truthy(redemption.get("redeemed"))),
    );
    out.insert(
        "coupon_trial_eligible".into(),
        Value::Bool(state == "eligible"),
    );
    out.insert(
        "coupon_ineligibility_reason".into(),
        Value::String(
            py_str_or_empty(payload.get("ineligibility_reason"))
                .trim()
                .to_string(),
        ),
    );
    out.insert(
        "coupon_redeemed_at".into(),
        Value::String(py_str_or_empty(redeemed_at_val)),
    );
    out.insert(
        "coupon_expires_at".into(),
        Value::String(py_str_or_empty(redemption.get("expires_at"))),
    );
    Ok(Value::Object(out))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accounts_and_coupon_check_match_python() {
        let body = json!({
            "accounts": {
                "11111111-1111-4111-8111-111111111111": {
                    "account": {"account_id": "11111111-1111-4111-8111-111111111111", "structure": "workspace", "plan_type": "team"},
                    "entitlement": {"has_active_subscription": true}
                },
                "default": {
                    "account": {"account_id": "22222222-2222-4222-8222-222222222222", "structure": "personal", "plan_type": "free"},
                    "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": false},
                    "eligible_promo_campaigns": {
                        "plus": {
                            "id": "plus-1-month-free",
                            "metadata": {
                                "title": "Free trial",
                                "discount": {"percentage": 100},
                                "duration": {"num_periods": 1, "period": "month"}
                            }
                        }
                    },
                    "eligible_offers": {"offers": [{"id": "off-1"}, {"id": ""}]}
                }
            }
        });
        let parsed = parse_accounts_check(body, None).unwrap();
        assert_eq!(parsed["ok"], true);
        assert_eq!(
            parsed["personal_account_id"],
            "22222222-2222-4222-8222-222222222222"
        );
        assert_eq!(parsed["plus_trial_eligible"], true);
        assert_eq!(parsed["plus_trial_campaign_id"], "plus-1-month-free");
        assert_eq!(parsed["eligible_offer_ids"], json!(["off-1"]));

        let coupon = parse_coupon_check(json!({
            "coupon": "plus-1-month-free",
            "state": "ELIGIBLE",
            "redemption": {"redeemed": false, "expires_at": "2026-12-31T00:00:00Z"}
        }))
        .unwrap();
        assert_eq!(coupon["coupon_trial_eligible"], true);
        assert_eq!(coupon["coupon_state"], "eligible");
    }
}
