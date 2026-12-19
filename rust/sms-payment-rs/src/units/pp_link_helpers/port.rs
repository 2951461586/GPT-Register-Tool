//! Rust port of proxy-template normalization/country rewriting and PayPal BA
//! approve-URL helpers from `sms_tool/payment/pp_link_helpers.py`.

#![forbid(unsafe_code)]

use std::sync::OnceLock;

use regex::{Captures, Regex};
use serde_json::Value;
use sms_py_common::proxy::{
    SplitUrl, normalize_proxy_str as normalize_proxy_url_str, py_urlsplit, unsplit_url,
};
use sms_py_common::pytext::{percent_decode, percent_encode, py_str_or_empty, py_trim};

struct RegexCache {
    host_port_left: Regex,
    user_region: Regex,
    ipwo_zone: Regex,
    kookeey_pw: Regex,
    pw_region: Regex,
    user_tail_cc: Regex,
    st_city: Regex,
}

fn rx() -> &'static RegexCache {
    static CACHE: OnceLock<RegexCache> = OnceLock::new();
    CACHE.get_or_init(|| RegexCache {
        host_port_left: Regex::new(r"^[a-zA-Z0-9.\-]+:\d+(?:\n?\z)").expect("valid regex"),
        user_region: Regex::new(r"(^|[-_])(region|geo|country)([-_])[A-Za-z]{2}([-_]|$)")
            .expect("valid regex"),
        ipwo_zone: Regex::new(r"(?i)((?:^|[_-])custom[_-]zone[_-])[A-Za-z]{2}($|[_-])")
            .expect("valid regex"),
        kookeey_pw: Regex::new(
            r"^(?P<base>.+?)-(?P<cc>[A-Za-z]{2})-(?P<sid>[A-Za-z0-9]+)-(?P<ttl>\d+[smhd])$",
        )
        .expect("valid regex"),
        pw_region: Regex::new(r"(?i)((?:^|[-_])(?:country|region|geo)[-_])([A-Za-z]{2})([-_]|$)")
            .expect("valid regex"),
        user_tail_cc: Regex::new(r"-[A-Za-z]{2}$").expect("valid regex"),
        st_city: Regex::new(r"-st-[^-@]+-city-[^-@]+(-sid-)").expect("valid regex"),
    })
}

fn rebuild_credentials(
    parsed: &SplitUrl,
    username: &str,
    password: &str,
    original: &str,
) -> String {
    if parsed.hostname.is_empty() {
        return original.to_string();
    }
    let mut host = if parsed.hostname.contains(':') && !parsed.hostname.starts_with('[') {
        format!("[{}]", parsed.hostname)
    } else {
        parsed.hostname.clone()
    };
    if let Some(p) = parsed.port
        && p != 0
    {
        host.push(':');
        host.push_str(&p.to_string());
    }
    if !username.is_empty() {
        let mut auth = percent_encode(username);
        if !password.is_empty() {
            auth.push(':');
            auth.push_str(&percent_encode(password));
        }
        host = format!("{auth}@{host}");
    }
    let scheme = if parsed.scheme.is_empty() {
        "http"
    } else {
        &parsed.scheme
    };
    unsplit_url(scheme, &host, &parsed.path, &parsed.query, &parsed.fragment)
}

fn retarget_region_str(value: &str, iso_raw: &str) -> String {
    let iso = py_trim(iso_raw).to_uppercase();
    if value.is_empty() || iso.is_empty() {
        return value.to_string();
    }
    let Some(parsed) = py_urlsplit(value) else {
        return value.to_string();
    };
    let mut username = percent_decode(&parsed.username);
    let mut password = percent_decode(&parsed.password);
    if username.is_empty() && password.is_empty() {
        return value.to_string();
    }
    let mut changed = false;
    let regs = rx();

    if regs.user_region.is_match(&username) {
        username = regs
            .user_region
            .replacen(&username, 1, |caps: &Captures<'_>| {
                format!("{}{}{}{}{}", &caps[1], &caps[2], &caps[3], iso, &caps[4])
            })
            .into_owned();
        changed = true;
    }
    if regs.ipwo_zone.is_match(&username) {
        username = regs
            .ipwo_zone
            .replacen(&username, 1, |caps: &Captures<'_>| {
                format!("{}{}{}", &caps[1], iso, &caps[2])
            })
            .into_owned();
        changed = true;
    }
    if let Some(caps) = regs.kookeey_pw.captures(&password) {
        password = format!(
            "{}-{}-{}-{}",
            &caps["base"], iso, &caps["sid"], &caps["ttl"]
        );
        changed = true;
    } else if regs.pw_region.is_match(&password) {
        password = regs
            .pw_region
            .replacen(&password, 1, |caps: &Captures<'_>| {
                let cc_out = if caps[2].chars().all(|c| c.is_lowercase()) {
                    iso.to_lowercase()
                } else {
                    iso.clone()
                };
                format!("{}{}{}", &caps[1], cc_out, &caps[3])
            })
            .into_owned();
        changed = true;
    }
    if changed {
        rebuild_credentials(&parsed, &username, &password, value)
    } else {
        value.to_string()
    }
}

fn normalize_proxy_template_str(raw: &str) -> String {
    let proxy = py_trim(raw);
    if proxy.is_empty() {
        return String::new();
    }
    if !proxy.contains('@') {
        let parts: Vec<&str> = proxy.split(':').collect();
        if parts.len() == 4
            && parts[0].contains('.')
            && !parts[1].is_empty()
            && parts[1].chars().all(|c| c.is_numeric())
        {
            return normalize_proxy_url_str(
                &format!("{}:{}@{}:{}", parts[2], parts[3], parts[0], parts[1]),
                "http",
            );
        }
        return normalize_proxy_url_str(proxy, "http");
    }
    let parts: Vec<&str> = proxy.split('@').collect();
    if parts.len() != 2 {
        return normalize_proxy_url_str(proxy, "http");
    }
    let (left, right) = (parts[0], parts[1]);
    if rx().host_port_left.is_match(left) && left.split(':').next().is_some_and(|h| h.contains('.'))
    {
        return normalize_proxy_url_str(&format!("{right}@{left}"), "http");
    }
    normalize_proxy_url_str(proxy, "http")
}

pub fn normalize_proxy_template(template: serde_json::Value) -> Result<String, String> {
    let s = py_str_or_empty(&template);
    Ok(normalize_proxy_template_str(&s))
}

pub fn proxy_for_country_template(
    template: serde_json::Value,
    country: serde_json::Value,
) -> Result<String, String> {
    let tmpl_s = py_str_or_empty(&template);
    let proxy = normalize_proxy_template_str(&tmpl_s);
    let country_s = py_str_or_empty(&country);
    let cc = py_trim(&country_s).to_uppercase();
    if proxy.is_empty() || cc.is_empty() {
        return Ok(proxy);
    }
    let Some((userinfo, host)) = proxy.rsplit_once('@') else {
        return Ok(proxy);
    };

    let canonical = normalize_proxy_url_str(&proxy, "http");
    let rewritten = retarget_region_str(&canonical, &cc);
    let regs = rx();
    if rewritten == proxy {
        if regs.user_tail_cc.is_match(userinfo) {
            let replaced_user = regs
                .user_tail_cc
                .replacen(userinfo, 1, format!("-{cc}").as_str());
            return Ok(normalize_proxy_url_str(
                &format!("{replaced_user}@{host}"),
                "http",
            ));
        }
        return Ok(proxy);
    }

    if cc != "JP"
        && let Some((rewritten_user, rewritten_host)) = rewritten.rsplit_once('@')
        && regs.st_city.is_match(rewritten_user)
    {
        let cleaned = regs.st_city.replacen(rewritten_user, 1, "-sid-");
        if cleaned != rewritten_user {
            return Ok(normalize_proxy_url_str(
                &format!("{cleaned}@{rewritten_host}"),
                "http",
            ));
        }
    }
    Ok(rewritten)
}

fn unquote_plus(s: &str) -> String {
    if !s.contains('%') && !s.contains('+') {
        return s.to_string();
    }
    let plus_replaced = s.replace('+', " ");
    percent_decode(&plus_replaced)
}

pub fn is_paypal_ba_approve_url(url: serde_json::Value) -> Result<bool, String> {
    let Value::String(raw) = url else {
        return Ok(false);
    };
    let Some(parsed) = py_urlsplit(&raw) else {
        return Ok(false);
    };
    let host = parsed.netloc.as_str();
    let is_paypal_host = host.eq_ignore_ascii_case("paypal.com")
        || (host.len() > 11
            && host.is_char_boundary(host.len() - 11)
            && host[host.len() - 11..].eq_ignore_ascii_case(".paypal.com"));
    if !is_paypal_host {
        return Ok(false);
    }
    let path = parsed.path.trim_end_matches('/');
    if !path.eq_ignore_ascii_case("/agreements/approve") {
        return Ok(false);
    }
    let mut ba_val: Option<String> = None;
    if !parsed.query.is_empty() {
        for pair in parsed.query.split('&') {
            if pair.is_empty() {
                continue;
            }
            let (k_raw, v_raw) = pair.split_once('=').unwrap_or((pair, ""));
            let is_ba_key =
                k_raw == "ba_token" || (k_raw.contains('%') && unquote_plus(k_raw) == "ba_token");
            if is_ba_key {
                ba_val = Some(unquote_plus(v_raw));
            }
        }
    }
    Ok(ba_val.is_some_and(|v| !py_trim(&v).is_empty()))
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn rewrites_country_and_strips_st_city() {
        let out = proxy_for_country_template(
            json!("http://user-region-US-st-ca-city-la-sid-abc123:pass@proxy.example:8080"),
            json!("DE"),
        )
        .unwrap();
        assert_eq!(
            out,
            "http://user-region-DE-sid-abc123:pass@proxy.example:8080"
        );
    }

    #[test]
    fn validates_paypal_ba_url() {
        assert!(
            is_paypal_ba_approve_url(json!(
                "https://www.paypal.com/agreements/approve?ba_token=BA-12345&x=1"
            ))
            .unwrap()
        );
        assert!(
            !is_paypal_ba_approve_url(json!(
                "https://evil-paypal.com.example/agreements/approve?ba_token=BA-12345"
            ))
            .unwrap()
        );
    }
}
