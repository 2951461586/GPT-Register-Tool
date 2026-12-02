//! PyO3 bindings for `proxy-screening-rs`.

#![allow(clippy::too_many_arguments)]

use std::borrow::Cow;
use std::collections::HashMap;

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn classify_network_type_inner(intel: Bound<'_, PyAny>) -> Result<String, String> {
    let intel: serde_json::Value = crate::pyconv::FromPy::from_py(&intel)?;
    let out = port::classify_network_type(intel)?;
    Ok(out)
}

/// `classify_network_type`.
#[pyfunction]
#[pyo3(name = "classify_network_type", signature = (intel))]
fn classify_network_type(intel: Bound<'_, PyAny>) -> PyResult<String> {
    classify_network_type_inner(intel).map_err(error)
}

#[inline]
fn attr_bool(obj: &Bound<'_, PyAny>, name: &Bound<'_, PyString>) -> bool {
    obj.getattr(name)
        .ok()
        .and_then(|v| v.is_truthy().ok())
        .unwrap_or(false)
}

#[inline]
fn py_str_cow<'a>(v: &'a Bound<'_, PyAny>) -> Cow<'a, str> {
    if v.is_none() {
        return Cow::Borrowed("");
    }
    if let Ok(s) = v.cast::<PyString>() {
        if let Ok(c) = s.to_cow() {
            return c;
        }
        return Cow::Owned(s.to_string_lossy().into_owned());
    }
    v.str()
        .map(|s| Cow::Owned(s.to_string_lossy().into_owned()))
        .unwrap_or(Cow::Borrowed(""))
}

#[inline]
fn py_as_int(obj: &Bound<'_, PyAny>, default: i64) -> i64 {
    if let Ok(i) = obj.extract::<i64>() {
        return i;
    }
    if let Ok(f) = obj.extract::<f64>()
        && f.is_finite()
    {
        return f as i64;
    }
    if let Ok(s) = obj.cast::<PyString>()
        && let Ok(c) = s.to_cow()
    {
        return c.trim().parse::<i64>().unwrap_or(default);
    }
    default
}

/// `aggregate_by_asn` — single-pass direct accumulation without per-sample intermediate structs.
#[pyfunction]
#[pyo3(name = "aggregate_by_asn", signature = (samples))]
fn aggregate_by_asn(py: Python<'_>, samples: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let k_asn = intern!(py, "asn");
    let k_isp = intern!(py, "isp");
    let k_country = intern!(py, "country");
    let k_target_country = intern!(py, "target_country");
    let k_reason_code = intern!(py, "reason_code");
    let k_network_type = intern!(py, "network_type");
    let k_eligible = intern!(py, "eligible");
    let k_latency_ms = intern!(py, "latency_ms");
    let k_quality_score = intern!(py, "quality_score");
    let k_first = intern!(py, "first");
    let k_second = intern!(py, "second");
    let k_ok = intern!(py, "ok");
    let k_ip = intern!(py, "ip");

    let mut group_idx: HashMap<String, usize> = HashMap::new();
    let mut groups: Vec<port::AsnGroupAcc> = Vec::new();

    for item_res in samples.try_iter()? {
        let item = item_res?;
        let asn_val = item.getattr(k_asn)?;
        let asn_cow = py_str_cow(&asn_val);
        if asn_cow.is_empty() {
            continue;
        }
        let g_idx = if let Some(&idx) = group_idx.get(asn_cow.as_ref()) {
            idx
        } else {
            let idx = groups.len();
            let owned = asn_cow.into_owned();
            group_idx.insert(owned.clone(), idx);
            groups.push(port::AsnGroupAcc {
                asn: owned,
                ..Default::default()
            });
            idx
        };
        let g = &mut groups[g_idx];
        let seen_pos = g.sample_count;
        g.sample_count += 1;

        if let Ok(lat_val) = item.getattr(k_latency_ms)
            && !lat_val.is_none()
        {
            g.latencies.push(py_as_int(&lat_val, 0));
        }
        if let Ok(q_val) = item.getattr(k_quality_score) {
            let q = py_as_int(&q_val, 0);
            if q != 0 {
                g.scores.push(q);
            }
        }
        if let Ok(isp_val) = item.getattr(k_isp) {
            let isp = py_str_cow(&isp_val);
            if !isp.is_empty() {
                if let Some((cnt, _)) = g.isp_counts.get_mut(isp.as_ref()) {
                    *cnt += 1;
                } else {
                    g.isp_counts.insert(isp.into_owned(), (1, seen_pos));
                }
            }
        }
        if attr_bool(&item, k_eligible) {
            g.eligible_count += 1;
        }
        if let Ok(nt_val) = item.getattr(k_network_type) {
            let nt = py_str_cow(&nt_val);
            if nt == port::NETWORK_RESIDENTIAL || nt == port::NETWORK_MOBILE {
                g.residential_count += 1;
            }
        }

        let first = item.getattr(k_first)?;
        let second = item.getattr(k_second)?;
        let first_ok = attr_bool(&first, k_ok);
        let second_ok = attr_bool(&second, k_ok);
        if first_ok {
            if second_ok {
                g.success_count += 1;
            }
            if let (Ok(f_ip), Ok(s_ip)) = (first.getattr(k_ip), second.getattr(k_ip))
                && py_str_cow(&f_ip) == py_str_cow(&s_ip)
            {
                g.stable_count += 1;
            }
        }

        if let Ok(c_val) = item.getattr(k_country) {
            let country = py_str_cow(&c_val);
            if !country.is_empty() {
                let target_val = item.getattr(k_target_country).ok();
                let target_cow = target_val
                    .as_ref()
                    .map(py_str_cow)
                    .unwrap_or(Cow::Borrowed(""));
                let matched = if !target_cow.is_empty() {
                    country == target_cow
                } else {
                    let rc_val = item.getattr(k_reason_code).ok();
                    let rc = rc_val.as_ref().map(py_str_cow).unwrap_or(Cow::Borrowed(""));
                    if rc == port::REASON_COUNTRY_MISMATCH {
                        false
                    } else {
                        let fc_val = first.getattr(k_country).ok();
                        let sc_val = second.getattr(k_country).ok();
                        let fc = fc_val.as_ref().map(py_str_cow).unwrap_or(Cow::Borrowed(""));
                        let sc = sc_val.as_ref().map(py_str_cow).unwrap_or(Cow::Borrowed(""));
                        if !fc.is_empty() && fc == sc {
                            country == fc
                        } else {
                            // `target_of` returns `sample.country` when non-empty!
                            true
                        }
                    }
                };
                if matched {
                    g.country_match_count += 1;
                }
            }
        }
    }

    let rows = port::finalize_asn_groups(groups);

    let k_sample_count = intern!(py, "sample_count");
    let k_success_count = intern!(py, "success_count");
    let k_eligible_count = intern!(py, "eligible_count");
    let k_country_match_rate = intern!(py, "country_match_rate");
    let k_stability_rate = intern!(py, "stability_rate");
    let k_residential_rate = intern!(py, "residential_rate");
    let k_median_latency_ms = intern!(py, "median_latency_ms");
    let k_median_quality_score = intern!(py, "median_quality_score");

    let mut py_rows = Vec::with_capacity(rows.len());
    for row in &rows {
        let d = PyDict::new(py);
        d.set_item(k_asn, &row.asn)?;
        d.set_item(k_isp, &row.isp)?;
        d.set_item(k_sample_count, row.sample_count)?;
        d.set_item(k_success_count, row.success_count)?;
        d.set_item(k_eligible_count, row.eligible_count)?;
        d.set_item(k_country_match_rate, row.country_match_rate)?;
        d.set_item(k_stability_rate, row.stability_rate)?;
        d.set_item(k_residential_rate, row.residential_rate)?;
        match row.median_latency_ms {
            Some(lat) => d.set_item(k_median_latency_ms, lat)?,
            None => d.set_item(k_median_latency_ms, py.None())?,
        }
        d.set_item(k_median_quality_score, row.median_quality_score)?;
        py_rows.push(d.into_any().unbind());
    }
    Ok(PyList::new(py, py_rows)?.into_any().unbind())
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "proxy_screening")?;
    sub.add_function(wrap_pyfunction!(classify_network_type, &sub)?)?;
    sub.add_function(wrap_pyfunction!(aggregate_by_asn, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
