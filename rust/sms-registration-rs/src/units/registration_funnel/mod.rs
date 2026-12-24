//! PyO3 bindings for `registration-funnel-rs`.

#![allow(clippy::too_many_arguments)]

use std::collections::{BTreeMap, HashSet};

use pyo3::exceptions::PyAttributeError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};

pub mod port;

#[inline]
fn is_mapping(obj: &Bound<'_, PyAny>, mapping_abc: &Bound<'_, PyAny>) -> bool {
    if obj.is_instance_of::<PyDict>() {
        return true;
    }
    if obj.is_none()
        || obj.is_instance_of::<PyString>()
        || obj.is_instance_of::<PyInt>()
        || obj.is_instance_of::<PyFloat>()
        || obj.is_instance_of::<PyBool>()
        || obj.is_instance_of::<PyList>()
    {
        return false;
    }
    obj.is_instance(mapping_abc).unwrap_or(false)
}

#[inline]
fn map_get<'py>(
    obj: &Bound<'py, PyAny>,
    key: &Bound<'py, PyString>,
    k_get: &Bound<'py, PyString>,
) -> Option<Bound<'py, PyAny>> {
    if let Ok(d) = obj.cast::<PyDict>() {
        return d.get_item(key).ok().flatten();
    }
    obj.call_method1(k_get, (key,)).ok()
}

#[inline]
fn py_is_space(c: char) -> bool {
    c.is_whitespace() || matches!(c, '\u{001c}'..='\u{001f}' | '\u{0085}')
}

#[inline]
fn str_trimmed_cow<'a>(obj: &'a Option<Bound<'_, PyAny>>) -> std::borrow::Cow<'a, str> {
    let Some(val) = obj else {
        return std::borrow::Cow::Borrowed("");
    };
    if let Ok(s) = val.cast::<PyString>() {
        if let Ok(c) = s.to_cow() {
            return match c {
                std::borrow::Cow::Borrowed(b) => {
                    std::borrow::Cow::Borrowed(b.trim_matches(py_is_space))
                }
                std::borrow::Cow::Owned(o) => {
                    std::borrow::Cow::Owned(o.trim_matches(py_is_space).to_string())
                }
            };
        }
        return std::borrow::Cow::Owned(s.to_string_lossy().trim_matches(py_is_space).to_string());
    }
    if !val.is_truthy().unwrap_or(false) {
        return std::borrow::Cow::Borrowed("");
    }
    val.str()
        .map(|s| std::borrow::Cow::Owned(s.to_string_lossy().trim_matches(py_is_space).to_string()))
        .unwrap_or(std::borrow::Cow::Borrowed(""))
}

#[inline]
fn str_trimmed(obj: Option<Bound<'_, PyAny>>) -> String {
    str_trimmed_cow(&obj).into_owned()
}

#[inline]
fn py_count(obj: Option<Bound<'_, PyAny>>) -> i64 {
    let Some(val) = obj else {
        return 0;
    };
    if !val.is_truthy().unwrap_or(false) {
        return 0;
    }
    if val.is_instance_of::<PyBool>() {
        return 1;
    }
    if let Ok(i) = val.extract::<i64>() {
        return i.max(0);
    }
    if let Ok(f) = val.extract::<f64>()
        && f.is_finite()
    {
        return (f as i64).max(0);
    }
    if let Ok(s) = val.extract::<String>() {
        return s
            .trim_matches(py_is_space)
            .parse::<i64>()
            .unwrap_or(0)
            .max(0);
    }
    0
}

#[inline]
fn py_int_or_zero(obj: Option<Bound<'_, PyAny>>) -> PyResult<i64> {
    let Some(val) = obj else {
        return Ok(0);
    };
    if !val.is_truthy()? {
        return Ok(0);
    }
    if val.is_instance_of::<PyBool>() {
        return Ok(1);
    }
    if let Ok(i) = val.extract::<i64>() {
        return Ok(i);
    }
    if let Ok(f) = val.extract::<f64>()
        && f.is_finite()
    {
        return Ok(f as i64);
    }
    let builtins = val.py().import("builtins")?;
    builtins.getattr("int")?.call1((val,))?.extract::<i64>()
}

fn btree_to_pydict(py: Python<'_>, map: &BTreeMap<String, i64>) -> PyResult<Py<PyAny>> {
    let d = PyDict::new(py);
    for (k, v) in map {
        d.set_item(k, *v)?;
    }
    Ok(d.into_any().unbind())
}

fn opt_rate_to_py(py: Python<'_>, rate: Option<f64>) -> PyResult<Py<PyAny>> {
    match rate {
        Some(v) => Ok(v.into_pyobject(py)?.into_any().unbind()),
        None => Ok(py.None()),
    }
}

fn opt_i64_to_py(py: Python<'_>, val: Option<i64>) -> PyResult<Py<PyAny>> {
    match val {
        Some(v) => Ok(v.into_pyobject(py)?.into_any().unbind()),
        None => Ok(py.None()),
    }
}

fn extract_str_set(obj: &Bound<'_, PyAny>) -> PyResult<HashSet<String>> {
    let mut set = HashSet::new();
    for item_res in obj.try_iter()? {
        let item = item_res?;
        if let Ok(s) = item.extract::<String>() {
            set.insert(s);
        } else {
            set.insert(item.str()?.to_string_lossy().into_owned());
        }
    }
    Ok(set)
}

fn merge_counter_map(
    target: &mut BTreeMap<String, i64>,
    source_opt: Option<Bound<'_, PyAny>>,
    mapping_abc: &Bound<'_, PyAny>,
    k_items: &Bound<'_, PyString>,
) -> PyResult<()> {
    let Some(src) = source_opt else {
        return Ok(());
    };
    if !src.is_truthy()? {
        return Ok(());
    }
    if let Ok(d) = src.cast::<PyDict>() {
        for (k, v) in d.iter() {
            let ks = k.str()?.to_string_lossy().into_owned();
            let delta = v.extract::<i64>()?;
            port::FunnelAccum::inc(target, &ks, delta);
        }
        return Ok(());
    }
    if is_mapping(&src, mapping_abc) {
        let items = src.call_method0(k_items)?;
        for pair_res in items.try_iter()? {
            let pair = pair_res?;
            let ks = pair.get_item(0)?.str()?.to_string_lossy().into_owned();
            let delta = pair.get_item(1)?.extract::<i64>()?;
            port::FunnelAccum::inc(target, &ks, delta);
        }
    }
    Ok(())
}

/// `summarize_registration_funnel`.
#[pyfunction]
#[pyo3(
    name = "summarize_registration_funnel",
    signature = (results, attempted, promotion, failure_classes, stages, classify_fn)
)]
fn summarize_registration_funnel(
    py: Python<'_>,
    results: &Bound<'_, PyAny>,
    attempted: i64,
    promotion: Option<&Bound<'_, PyAny>>,
    failure_classes: &Bound<'_, PyAny>,
    stages: &Bound<'_, PyAny>,
    classify_fn: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let mapping_abc = py.import("collections.abc")?.getattr("Mapping")?;
    let fc_set = extract_str_set(failure_classes)?;
    let stage_set = extract_str_set(stages)?;

    let k_get = intern!(py, "get");
    let k_success = intern!(py, "success");
    let k_failure_class = intern!(py, "failure_class");
    let k_reg_machine = intern!(py, "registration_machine");
    let k_history = intern!(py, "history");
    let k_state = intern!(py, "state");
    let k_proxy_audit = intern!(py, "proxy_audit");
    let k_expected_country = intern!(py, "expected_country");
    let k_actual_country = intern!(py, "actual_country");
    let k_edge_hits = intern!(py, "edge_challenge_hits");
    let k_edge_unknown = intern!(py, "edge_challenge_unknown");
    let k_edge_rotations = intern!(py, "edge_challenge_rotations");
    let k_edge_rotate_failed = intern!(py, "edge_challenge_rotate_failed");
    let k_identity_context = intern!(py, "identity_context");
    let k_auth_fp = intern!(py, "auth_fingerprint_profile");
    let k_fp_key = intern!(py, "fingerprint_key");
    let k_browser_fp = intern!(py, "browser_fingerprint_profile");
    let k_device_id = intern!(py, "device_id");
    let k_device_identity = intern!(py, "device_identity");
    let k_reused = intern!(py, "reused");
    let k_seeded = intern!(py, "seeded");

    let mut acc = port::FunnelAccum::default();
    let attempted = attempted.max(0);

    for item_res in results.try_iter()? {
        let row = item_res?;
        if !is_mapping(&row, &mapping_abc) {
            continue;
        }
        acc.row_count += 1;
        let success = map_get(&row, k_success, k_get)
            .and_then(|v| v.is_truthy().ok())
            .unwrap_or(false);

        // Proxy audit: egress consistency + edge challenge counters
        let audit_opt = map_get(&row, k_proxy_audit, k_get).filter(|v| is_mapping(v, &mapping_abc));
        if let Some(ref audit) = audit_opt {
            let exp_val = map_get(audit, k_expected_country, k_get);
            let act_val = map_get(audit, k_actual_country, k_get);
            let expected = str_trimmed_cow(&exp_val);
            let actual = str_trimmed_cow(&act_val);
            let verdict = if !expected.is_empty() && !actual.is_empty() {
                if expected.is_ascii() && actual.is_ascii() {
                    if expected.eq_ignore_ascii_case(&actual) {
                        "matched"
                    } else {
                        "mismatch"
                    }
                } else if expected.to_uppercase() == actual.to_uppercase() {
                    "matched"
                } else {
                    "mismatch"
                }
            } else {
                "unknown"
            };
            port::FunnelAccum::inc(&mut acc.egress_checks, verdict, 1);

            acc.edge_hits += py_count(map_get(audit, k_edge_hits, k_get));
            acc.edge_unknown += py_count(map_get(audit, k_edge_unknown, k_get));
            acc.edge_rotations += py_count(map_get(audit, k_edge_rotations, k_get));
            acc.edge_rotate_failed += py_count(map_get(audit, k_edge_rotate_failed, k_get));
        } else {
            port::FunnelAccum::inc(&mut acc.egress_checks, "unknown", 1);
        }

        // Device identity over every attempt
        let dev_id_opt =
            map_get(&row, k_device_identity, k_get).filter(|v| is_mapping(v, &mapping_abc));
        if let Some(ref dev) = dev_id_opt {
            match map_get(dev, k_reused, k_get) {
                Some(flag) if flag.is_instance_of::<PyBool>() => {
                    if flag.is_truthy().unwrap_or(false) {
                        acc.dev_reused += 1;
                    } else {
                        acc.dev_fresh += 1;
                    }
                }
                _ => acc.dev_unknown += 1,
            }
            let seeded_val = map_get(dev, k_seeded, k_get);
            if str_trimmed_cow(&seeded_val).eq_ignore_ascii_case("email") {
                acc.dev_seeded_by_email += 1;
            }
        } else {
            acc.dev_unknown += 1;
        }

        if success {
            acc.registered += 1;
            let identity_opt =
                map_get(&row, k_identity_context, k_get).filter(|v| is_mapping(v, &mapping_abc));
            let fp_val = map_get(&row, k_auth_fp, k_get);
            let dev_val = map_get(&row, k_device_id, k_get);
            let fp = str_trimmed_cow(&fp_val);
            let dev = str_trimmed_cow(&dev_val);
            let (saved_fp_val, saved_dev_val) = if let Some(ref ident) = identity_opt {
                // Browser drivers store the matching profile in
                // ``browser_fingerprint_profile``; ``fingerprint_key`` is the
                // unrelated protocol-pool key.
                let browser_fp = map_get(ident, k_browser_fp, k_get);
                let saved_fp = if str_trimmed_cow(&browser_fp).is_empty() {
                    map_get(ident, k_fp_key, k_get)
                } else {
                    browser_fp
                };
                (saved_fp, map_get(ident, k_device_id, k_get))
            } else {
                (None, None)
            };
            let saved_fp = str_trimmed_cow(&saved_fp_val);
            let saved_dev = str_trimmed_cow(&saved_dev_val);
            let fp_verdict = if !fp.is_empty() && !saved_fp.is_empty() {
                if fp.is_ascii() && saved_fp.is_ascii() {
                    if fp.eq_ignore_ascii_case(&saved_fp) {
                        "matched"
                    } else {
                        "mismatch"
                    }
                } else if fp.to_lowercase() == saved_fp.to_lowercase() {
                    "matched"
                } else {
                    "mismatch"
                }
            } else {
                "unknown"
            };
            let dev_verdict = if !dev.is_empty() && !saved_dev.is_empty() {
                if dev == saved_dev {
                    "matched"
                } else {
                    "mismatch"
                }
            } else {
                "unknown"
            };
            port::FunnelAccum::inc(&mut acc.fingerprint_checks, fp_verdict, 1);
            port::FunnelAccum::inc(&mut acc.device_checks, dev_verdict, 1);
        } else {
            let fc_val = map_get(&row, k_failure_class, k_get);
            let fc_cow = str_trimmed_cow(&fc_val);
            let mut code_cow: std::borrow::Cow<'_, str> =
                if fc_cow.bytes().any(|b| b.is_ascii_uppercase()) || !fc_cow.is_ascii() {
                    std::borrow::Cow::Owned(fc_cow.to_lowercase())
                } else {
                    fc_cow
                };
            if !fc_set.contains(code_cow.as_ref()) {
                let classified = classify_fn.call1((&row,))?;
                code_cow =
                    std::borrow::Cow::Owned(classified.str()?.to_string_lossy().into_owned());
            }
            let final_class = if fc_set.contains(code_cow.as_ref()) {
                code_cow.as_ref()
            } else {
                "unknown"
            };
            port::FunnelAccum::inc(&mut acc.by_class, final_class, 1);

            let mut stage: Option<String> = None;
            if let Some(machine) = map_get(&row, k_reg_machine, k_get)
                && is_mapping(&machine, &mapping_abc)
                && let Some(hist_any) = map_get(&machine, k_history, k_get)
                && let Ok(hist) = hist_any.cast::<PyList>()
            {
                let len = hist.len();
                for idx in (0..len).rev() {
                    if let Ok(tr) = hist.get_item(idx)
                        && is_mapping(&tr, &mapping_abc)
                        && let Some(st_val) = map_get(&tr, k_state, k_get)
                        && let Ok(st_py) = st_val.cast::<PyString>()
                        && let Ok(st_cow) = st_py.to_cow()
                        && stage_set.contains(st_cow.as_ref())
                    {
                        stage = Some(st_cow.into_owned());
                        break;
                    }
                }
            }
            port::FunnelAccum::inc(&mut acc.by_stage, stage.as_deref().unwrap_or("unknown"), 1);
        }
    }

    // Promotion block
    let promo_map = promotion.filter(|p| is_mapping(p, &mapping_abc));
    let checked = promo_map.is_some();
    let mut promo_sources: BTreeMap<String, i64> = BTreeMap::new();
    let (probe_total, probe_ok, eligible, unauthorized, transport_failed) = if let Some(promo) =
        promo_map
    {
        let total = py_int_or_zero(map_get(promo, intern!(py, "total"), k_get))?.max(0);
        let ok = py_int_or_zero(map_get(promo, k_success, k_get))?.max(0);
        let elig = py_int_or_zero(map_get(promo, intern!(py, "trial_eligible"), k_get))?.max(0);
        let unauth = py_int_or_zero(map_get(promo, intern!(py, "unauthorized"), k_get))?.max(0);
        let tf = py_int_or_zero(map_get(promo, intern!(py, "transport_failed"), k_get))?.max(0);
        if let Some(res_any) = map_get(promo, intern!(py, "results"), k_get)
            && let Ok(res_list) = res_any.cast::<PyList>()
        {
            let k_probe = intern!(py, "probe");
            let k_proxy_source = intern!(py, "proxy_source");
            for prow in res_list.iter() {
                if !is_mapping(&prow, &mapping_abc) {
                    continue;
                }
                let src =
                    match map_get(&prow, k_probe, k_get).filter(|v| is_mapping(v, &mapping_abc)) {
                        Some(probe) => {
                            str_trimmed(map_get(&probe, k_proxy_source, k_get)).to_lowercase()
                        }
                        None => String::new(),
                    };
                let key = if port::is_valid_proxy_source(&src) {
                    src.as_str()
                } else {
                    "unknown"
                };
                port::FunnelAccum::inc(&mut promo_sources, key, 1);
            }
        }
        (Some(total), Some(ok), Some(elig), Some(unauth), Some(tf))
    } else {
        (None, None, None, None, None)
    };

    let out = PyDict::new(py);
    out.set_item(intern!(py, "attempted"), attempted)?;
    out.set_item(intern!(py, "registered"), acc.registered)?;
    out.set_item(
        intern!(py, "registered_per_attempted"),
        opt_rate_to_py(py, port::py_rate_4(acc.registered, attempted))?,
    )?;
    out.set_item(
        intern!(py, "unreported"),
        (attempted - acc.row_count).max(0),
    )?;
    out.set_item(
        intern!(py, "registration_failures_by_class"),
        btree_to_pydict(py, &acc.by_class)?,
    )?;
    out.set_item(
        intern!(py, "registration_failures_by_stage"),
        btree_to_pydict(py, &acc.by_stage)?,
    )?;
    out.set_item(
        intern!(py, "egress_country_consistency"),
        btree_to_pydict(py, &acc.egress_checks)?,
    )?;
    out.set_item(
        intern!(py, "fingerprint_consistency"),
        btree_to_pydict(py, &acc.fingerprint_checks)?,
    )?;
    out.set_item(
        intern!(py, "device_consistency"),
        btree_to_pydict(py, &acc.device_checks)?,
    )?;

    let edge_dict = PyDict::new(py);
    edge_dict.set_item(intern!(py, "hits"), acc.edge_hits)?;
    edge_dict.set_item(intern!(py, "unknown"), acc.edge_unknown)?;
    edge_dict.set_item(intern!(py, "rotations"), acc.edge_rotations)?;
    edge_dict.set_item(intern!(py, "rotate_failed"), acc.edge_rotate_failed)?;
    out.set_item(intern!(py, "edge_challenge"), edge_dict)?;

    let dev_dict = PyDict::new(py);
    dev_dict.set_item(intern!(py, "reused"), acc.dev_reused)?;
    dev_dict.set_item(intern!(py, "fresh"), acc.dev_fresh)?;
    dev_dict.set_item(intern!(py, "unknown"), acc.dev_unknown)?;
    dev_dict.set_item(intern!(py, "seeded_by_email"), acc.dev_seeded_by_email)?;
    out.set_item(intern!(py, "device_identity"), dev_dict)?;

    let promo_dict = PyDict::new(py);
    promo_dict.set_item(intern!(py, "checked"), checked)?;
    promo_dict.set_item(intern!(py, "total"), opt_i64_to_py(py, probe_total)?)?;
    promo_dict.set_item(intern!(py, "successful"), opt_i64_to_py(py, probe_ok)?)?;
    promo_dict.set_item(
        intern!(py, "failed"),
        opt_i64_to_py(
            py,
            if checked {
                Some((probe_total.unwrap_or(0) - probe_ok.unwrap_or(0)).max(0))
            } else {
                None
            },
        )?,
    )?;
    promo_dict.set_item(
        intern!(py, "successful_per_registered"),
        opt_rate_to_py(
            py,
            if checked {
                port::py_rate_4(probe_ok.unwrap_or(0), acc.registered)
            } else {
                None
            },
        )?,
    )?;
    promo_dict.set_item(
        intern!(py, "unauthorized"),
        opt_i64_to_py(py, unauthorized)?,
    )?;
    promo_dict.set_item(
        intern!(py, "transport_failed"),
        opt_i64_to_py(py, transport_failed)?,
    )?;
    promo_dict.set_item(intern!(py, "trial_eligible"), opt_i64_to_py(py, eligible)?)?;
    promo_dict.set_item(
        intern!(py, "eligible_per_successful_probe"),
        opt_rate_to_py(
            py,
            if checked {
                port::py_rate_4(eligible.unwrap_or(0), probe_ok.unwrap_or(0))
            } else {
                None
            },
        )?,
    )?;
    promo_dict.set_item(
        intern!(py, "probe_proxy_sources"),
        btree_to_pydict(py, &promo_sources)?,
    )?;
    out.set_item(intern!(py, "promotion"), promo_dict)?;
    Ok(out.into_any().unbind())
}

/// `combine_registration_funnels`.
#[pyfunction]
#[pyo3(name = "combine_registration_funnels", signature = (funnels))]
fn combine_registration_funnels(py: Python<'_>, funnels: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let mapping_abc = py.import("collections.abc")?.getattr("Mapping")?;
    let k_get = intern!(py, "get");
    let k_items = intern!(py, "items");
    let k_attempted = intern!(py, "attempted");
    let k_registered = intern!(py, "registered");
    let k_unreported = intern!(py, "unreported");
    let k_by_class = intern!(py, "registration_failures_by_class");
    let k_by_stage = intern!(py, "registration_failures_by_stage");
    let k_egress = intern!(py, "egress_country_consistency");
    let k_fp = intern!(py, "fingerprint_consistency");
    let k_dev_cons = intern!(py, "device_consistency");
    let k_edge = intern!(py, "edge_challenge");
    let k_dev_ident = intern!(py, "device_identity");
    let k_promotion = intern!(py, "promotion");
    let k_checked = intern!(py, "checked");
    let k_total = intern!(py, "total");
    let k_successful = intern!(py, "successful");
    let k_unauthorized = intern!(py, "unauthorized");
    let k_transport_failed = intern!(py, "transport_failed");
    let k_trial_eligible = intern!(py, "trial_eligible");
    let k_probe_proxy_sources = intern!(py, "probe_proxy_sources");
    let k_hits = intern!(py, "hits");
    let k_unknown = intern!(py, "unknown");
    let k_rotations = intern!(py, "rotations");
    let k_rotate_failed = intern!(py, "rotate_failed");
    let k_reused = intern!(py, "reused");
    let k_fresh = intern!(py, "fresh");
    let k_seeded_by_email = intern!(py, "seeded_by_email");

    let mut attempted = 0i64;
    let mut registered = 0i64;
    let mut unreported = 0i64;
    let mut classes: BTreeMap<String, i64> = BTreeMap::new();
    let mut stages: BTreeMap<String, i64> = BTreeMap::new();
    let mut egress: BTreeMap<String, i64> = BTreeMap::new();
    let mut fingerprint: BTreeMap<String, i64> = BTreeMap::new();
    let mut devices: BTreeMap<String, i64> = BTreeMap::new();
    let mut sources: BTreeMap<String, i64> = BTreeMap::new();
    let mut edge_hits = 0i64;
    let mut edge_unknown = 0i64;
    let mut edge_rotations = 0i64;
    let mut edge_rotate_failed = 0i64;
    let mut dev_reused = 0i64;
    let mut dev_fresh = 0i64;
    let mut dev_unknown = 0i64;
    let mut dev_seeded_by_email = 0i64;

    let mut checked_any = false;
    let mut probe_total = 0i64;
    let mut probe_ok = 0i64;
    let mut unauthorized = 0i64;
    let mut transport_failed = 0i64;
    let mut eligible = 0i64;

    for row_res in funnels.try_iter()? {
        let row = row_res?;
        // Python's ``row.get(...)`` raises AttributeError when an element of
        // ``funnels`` is not a mapping (e.g. ``combine_registration_funnels("x")``).
        // ``map_get`` swallows that error, so the strictness has to be explicit
        // (uncovered by the 2026-12-20 recorded-case expansion).
        if !is_mapping(&row, &mapping_abc) {
            let type_name = row
                .get_type()
                .name()
                .map(|n| n.to_string())
                .unwrap_or_else(|_| "object".to_string());
            return Err(PyAttributeError::new_err(format!(
                "'{type_name}' object has no attribute 'get'"
            )));
        }
        attempted += py_int_or_zero(map_get(&row, k_attempted, k_get))?;
        registered += py_int_or_zero(map_get(&row, k_registered, k_get))?;
        unreported += py_int_or_zero(map_get(&row, k_unreported, k_get))?;

        merge_counter_map(
            &mut classes,
            map_get(&row, k_by_class, k_get),
            &mapping_abc,
            k_items,
        )?;
        merge_counter_map(
            &mut stages,
            map_get(&row, k_by_stage, k_get),
            &mapping_abc,
            k_items,
        )?;
        merge_counter_map(
            &mut egress,
            map_get(&row, k_egress, k_get),
            &mapping_abc,
            k_items,
        )?;
        merge_counter_map(
            &mut fingerprint,
            map_get(&row, k_fp, k_get),
            &mapping_abc,
            k_items,
        )?;
        merge_counter_map(
            &mut devices,
            map_get(&row, k_dev_cons, k_get),
            &mapping_abc,
            k_items,
        )?;

        if let Some(edge) = map_get(&row, k_edge, k_get).filter(|v| is_mapping(v, &mapping_abc)) {
            edge_hits += py_count(map_get(&edge, k_hits, k_get));
            edge_unknown += py_count(map_get(&edge, k_unknown, k_get));
            edge_rotations += py_count(map_get(&edge, k_rotations, k_get));
            edge_rotate_failed += py_count(map_get(&edge, k_rotate_failed, k_get));
        }

        if let Some(dev) = map_get(&row, k_dev_ident, k_get).filter(|v| is_mapping(v, &mapping_abc))
        {
            dev_reused += py_count(map_get(&dev, k_reused, k_get));
            dev_fresh += py_count(map_get(&dev, k_fresh, k_get));
            dev_unknown += py_count(map_get(&dev, k_unknown, k_get));
            dev_seeded_by_email += py_count(map_get(&dev, k_seeded_by_email, k_get));
        }

        if let Some(promo) = map_get(&row, k_promotion, k_get)
            && promo.is_truthy()?
            && map_get(&promo, k_checked, k_get)
                .and_then(|v| v.is_truthy().ok())
                .unwrap_or(false)
        {
            checked_any = true;
            probe_total += py_int_or_zero(map_get(&promo, k_total, k_get))?;
            probe_ok += py_int_or_zero(map_get(&promo, k_successful, k_get))?;
            unauthorized += py_int_or_zero(map_get(&promo, k_unauthorized, k_get))?;
            transport_failed += py_int_or_zero(map_get(&promo, k_transport_failed, k_get))?;
            eligible += py_int_or_zero(map_get(&promo, k_trial_eligible, k_get))?;
            merge_counter_map(
                &mut sources,
                map_get(&promo, k_probe_proxy_sources, k_get),
                &mapping_abc,
                k_items,
            )?;
        }
    }

    let out = PyDict::new(py);
    out.set_item(k_attempted, attempted)?;
    out.set_item(k_registered, registered)?;
    out.set_item(
        intern!(py, "registered_per_attempted"),
        opt_rate_to_py(py, port::py_rate_4(registered, attempted))?,
    )?;
    out.set_item(k_unreported, unreported)?;
    out.set_item(k_by_class, btree_to_pydict(py, &classes)?)?;
    out.set_item(k_by_stage, btree_to_pydict(py, &stages)?)?;
    out.set_item(k_egress, btree_to_pydict(py, &egress)?)?;
    out.set_item(k_fp, btree_to_pydict(py, &fingerprint)?)?;
    out.set_item(k_dev_cons, btree_to_pydict(py, &devices)?)?;

    let edge_dict = PyDict::new(py);
    edge_dict.set_item(k_hits, edge_hits)?;
    edge_dict.set_item(k_unknown, edge_unknown)?;
    edge_dict.set_item(k_rotations, edge_rotations)?;
    edge_dict.set_item(k_rotate_failed, edge_rotate_failed)?;
    out.set_item(k_edge, edge_dict)?;

    let dev_dict = PyDict::new(py);
    dev_dict.set_item(k_reused, dev_reused)?;
    dev_dict.set_item(k_fresh, dev_fresh)?;
    dev_dict.set_item(k_unknown, dev_unknown)?;
    dev_dict.set_item(k_seeded_by_email, dev_seeded_by_email)?;
    out.set_item(k_dev_ident, dev_dict)?;

    let promo_dict = PyDict::new(py);
    promo_dict.set_item(k_checked, checked_any)?;
    promo_dict.set_item(
        k_total,
        opt_i64_to_py(py, checked_any.then_some(probe_total))?,
    )?;
    promo_dict.set_item(
        k_successful,
        opt_i64_to_py(py, checked_any.then_some(probe_ok))?,
    )?;
    promo_dict.set_item(
        intern!(py, "failed"),
        opt_i64_to_py(py, checked_any.then_some((probe_total - probe_ok).max(0)))?,
    )?;
    promo_dict.set_item(
        intern!(py, "successful_per_registered"),
        opt_rate_to_py(
            py,
            if checked_any {
                port::py_rate_4(probe_ok, registered)
            } else {
                None
            },
        )?,
    )?;
    promo_dict.set_item(
        k_unauthorized,
        opt_i64_to_py(py, checked_any.then_some(unauthorized))?,
    )?;
    promo_dict.set_item(
        k_transport_failed,
        opt_i64_to_py(py, checked_any.then_some(transport_failed))?,
    )?;
    promo_dict.set_item(
        k_trial_eligible,
        opt_i64_to_py(py, checked_any.then_some(eligible))?,
    )?;
    promo_dict.set_item(
        intern!(py, "eligible_per_successful_probe"),
        opt_rate_to_py(
            py,
            if checked_any {
                port::py_rate_4(eligible, probe_ok)
            } else {
                None
            },
        )?,
    )?;
    promo_dict.set_item(k_probe_proxy_sources, btree_to_pydict(py, &sources)?)?;
    out.set_item(k_promotion, promo_dict)?;
    Ok(out.into_any().unbind())
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "registration_funnel")?;
    sub.add_function(wrap_pyfunction!(summarize_registration_funnel, &sub)?)?;
    sub.add_function(wrap_pyfunction!(combine_registration_funnels, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
