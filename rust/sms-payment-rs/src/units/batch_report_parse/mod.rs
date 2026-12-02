//! PyO3 bindings for `batch-report-parse-rs`.

#![allow(clippy::too_many_arguments)]

use std::borrow::Cow;
use std::collections::HashMap;

use pyo3::exceptions::PyBaseException;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString, PyTuple};

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn safe_batch_id_inner(value: Option<String>) -> Result<String, String> {
    let out = port::safe_batch_id(value)?;
    Ok(out)
}

/// `safe_batch_id`.
#[pyfunction]
#[pyo3(name = "safe_batch_id", signature = (value))]
fn safe_batch_id(value: Option<String>) -> PyResult<String> {
    safe_batch_id_inner(value).map_err(error)
}

fn account_ref_inner(email: Option<String>) -> Result<String, String> {
    let out = port::account_ref(email)?;
    Ok(out)
}

/// `account_ref`.
#[pyfunction]
#[pyo3(name = "account_ref", signature = (email))]
fn account_ref(email: Option<String>) -> PyResult<String> {
    account_ref_inner(email).map_err(error)
}

#[inline]
fn dict_get<'py>(d: &Bound<'py, PyDict>, k: &Bound<'py, PyString>) -> Option<Bound<'py, PyAny>> {
    d.get_item(k).ok().flatten()
}

#[inline]
fn is_truthy_opt(v: Option<Bound<'_, PyAny>>) -> bool {
    v.and_then(|x| x.is_truthy().ok()).unwrap_or(false)
}

#[inline]
fn is_strict_true_opt(v: Option<Bound<'_, PyAny>>) -> bool {
    match v {
        Some(x) => x.is_instance_of::<PyBool>() && x.is_truthy().unwrap_or(false),
        None => false,
    }
}

#[inline]
fn str_cow_or_empty<'a>(v: &'a Option<Bound<'_, PyAny>>) -> Cow<'a, str> {
    let Some(x) = v else {
        return Cow::Borrowed("");
    };
    if let Ok(s) = x.cast::<PyString>() {
        if let Ok(c) = s.to_cow() {
            return c;
        }
        return Cow::Owned(s.to_string_lossy().into_owned());
    }
    if !x.is_truthy().unwrap_or(false) {
        return Cow::Borrowed("");
    }
    x.str()
        .map(|s| Cow::Owned(s.to_string_lossy().into_owned()))
        .unwrap_or(Cow::Borrowed(""))
}

#[inline]
fn str_or_empty_opt(v: Option<Bound<'_, PyAny>>) -> String {
    str_cow_or_empty(&v).into_owned()
}

struct BatchKeys<'py> {
    probed: &'py Bound<'py, PyString>,
    refreshed: &'py Bound<'py, PyString>,
    authenticated: &'py Bound<'py, PyString>,
    eligible: &'py Bound<'py, PyString>,
    capability_probed: &'py Bound<'py, PyString>,
    classification: &'py Bound<'py, PyString>,
    attempted: &'py Bound<'py, PyString>,
    ok: &'py Bound<'py, PyString>,
    decision: &'py Bound<'py, PyString>,
    url: &'py Bound<'py, PyString>,
    url_present: &'py Bound<'py, PyString>,
    qr_path: &'py Bound<'py, PyString>,
    qr_path_present: &'py Bound<'py, PyString>,
    auth: &'py Bound<'py, PyString>,
    terminal: &'py Bound<'py, PyString>,
    terminal_state: &'py Bound<'py, PyString>,
    status: &'py Bound<'py, PyString>,
    state: &'py Bound<'py, PyString>,
    requires_reconciliation: &'py Bound<'py, PyString>,
    retryable: &'py Bound<'py, PyString>,
}

impl<'py> BatchKeys<'py> {
    fn new(py: Python<'py>) -> Self {
        Self {
            probed: intern!(py, "probed"),
            refreshed: intern!(py, "refreshed"),
            authenticated: intern!(py, "authenticated"),
            eligible: intern!(py, "eligible"),
            capability_probed: intern!(py, "capability_probed"),
            classification: intern!(py, "classification"),
            attempted: intern!(py, "attempted"),
            ok: intern!(py, "ok"),
            decision: intern!(py, "decision"),
            url: intern!(py, "url"),
            url_present: intern!(py, "url_present"),
            qr_path: intern!(py, "qr_path"),
            qr_path_present: intern!(py, "qr_path_present"),
            auth: intern!(py, "auth"),
            terminal: intern!(py, "terminal"),
            terminal_state: intern!(py, "terminal_state"),
            status: intern!(py, "status"),
            state: intern!(py, "state"),
            requires_reconciliation: intern!(py, "requires_reconciliation"),
            retryable: intern!(py, "retryable"),
        }
    }
}

fn record_py_row(row: &Bound<'_, PyDict>, keys: &BatchKeys<'_>, acc: &mut port::BatchCounters) {
    let probed = is_truthy_opt(dict_get(row, keys.probed));
    let refreshed = is_truthy_opt(dict_get(row, keys.refreshed));
    let authenticated = is_truthy_opt(dict_get(row, keys.authenticated));
    let eligible_is_true = is_strict_true_opt(dict_get(row, keys.eligible));
    let capability_probed = is_truthy_opt(dict_get(row, keys.capability_probed));
    let classification_is_unknown = capability_probed && {
        let cls_val = dict_get(row, keys.classification);
        str_cow_or_empty(&cls_val).as_ref() == "unknown"
    };
    let attempted = is_truthy_opt(dict_get(row, keys.attempted));
    let ok = is_truthy_opt(dict_get(row, keys.ok));
    let dec_val = dict_get(row, keys.decision);
    let decision = str_cow_or_empty(&dec_val);

    let url_val = dict_get(row, keys.url);
    let url_truthy = url_val
        .as_ref()
        .and_then(|v| v.is_truthy().ok())
        .unwrap_or(false);
    let url_present = is_truthy_opt(dict_get(row, keys.url_present));
    let url_present_or_url = url_truthy || url_present;

    let mut qr_path_or_present_or_url_present = false;
    let mut url_has_momo = false;
    if ok && decision.as_ref() == "ready_with_qr" {
        qr_path_or_present_or_url_present = url_present
            || is_truthy_opt(dict_get(row, keys.qr_path))
            || is_truthy_opt(dict_get(row, keys.qr_path_present));
        if !qr_path_or_present_or_url_present && url_truthy {
            let url_cow = str_cow_or_empty(&url_val);
            url_has_momo = url_cow.to_lowercase().contains("payment.momo.vn");
        }
    }

    let auth_terminal = match dict_get(row, keys.auth) {
        Some(a) if a.is_truthy().unwrap_or(false) => {
            if let Ok(auth_dict) = a.cast::<PyDict>() {
                is_truthy_opt(dict_get(auth_dict, keys.terminal))
            } else {
                a.call_method1(intern!(row.py(), "get"), (keys.terminal,))
                    .ok()
                    .and_then(|v| v.is_truthy().ok())
                    .unwrap_or(false)
            }
        }
        _ => false,
    };

    let t1_val = dict_get(row, keys.terminal_state);
    let t1_cow = str_cow_or_empty(&t1_val);
    let (t2_val, t3_val);
    let terminal_raw: &str = if !t1_cow.is_empty() {
        t1_cow.as_ref()
    } else {
        t2_val = dict_get(row, keys.status);
        let t2_cow = str_cow_or_empty(&t2_val);
        if !t2_cow.is_empty() {
            // store via owned only when needed
            return {
                let ts_lower = if t2_cow.bytes().any(|b| b.is_ascii_uppercase()) || !t2_cow.is_ascii() {
                    Cow::Owned(t2_cow.to_lowercase())
                } else {
                    t2_cow
                };
                acc.record_row(
                    probed,
                    refreshed,
                    authenticated,
                    eligible_is_true,
                    capability_probed,
                    classification_is_unknown,
                    attempted,
                    ok,
                    decision.as_ref(),
                    url_present_or_url,
                    qr_path_or_present_or_url_present,
                    url_has_momo,
                    auth_terminal,
                    ts_lower.as_ref(),
                    is_strict_true_opt(dict_get(row, keys.requires_reconciliation)),
                    is_strict_true_opt(dict_get(row, keys.retryable)),
                );
            };
        }
        t3_val = dict_get(row, keys.state);
        let t3_cow = str_cow_or_empty(&t3_val);
        let ts_lower = if t3_cow.bytes().any(|b| b.is_ascii_uppercase()) || !t3_cow.is_ascii() {
            Cow::Owned(t3_cow.to_lowercase())
        } else {
            t3_cow
        };
        acc.record_row(
            probed,
            refreshed,
            authenticated,
            eligible_is_true,
            capability_probed,
            classification_is_unknown,
            attempted,
            ok,
            decision.as_ref(),
            url_present_or_url,
            qr_path_or_present_or_url_present,
            url_has_momo,
            auth_terminal,
            ts_lower.as_ref(),
            is_strict_true_opt(dict_get(row, keys.requires_reconciliation)),
            is_strict_true_opt(dict_get(row, keys.retryable)),
        );
        return;
    };
    let terminal_state_lower: Cow<'_, str> =
        if terminal_raw.bytes().any(|b| b.is_ascii_uppercase()) || !terminal_raw.is_ascii() {
            Cow::Owned(terminal_raw.to_lowercase())
        } else {
            Cow::Borrowed(terminal_raw)
        };

    let reconciliation_is_true = is_strict_true_opt(dict_get(row, keys.requires_reconciliation));
    let retryable_is_true = is_strict_true_opt(dict_get(row, keys.retryable));

    acc.record_row(
        probed,
        refreshed,
        authenticated,
        eligible_is_true,
        capability_probed,
        classification_is_unknown,
        attempted,
        ok,
        decision.as_ref(),
        url_present_or_url,
        qr_path_or_present_or_url_present,
        url_has_momo,
        auth_terminal,
        terminal_state_lower.as_ref(),
        reconciliation_is_true,
        retryable_is_true,
    );
}

fn fill_counts_dict(
    py: Python<'_>,
    d: &Bound<'_, PyDict>,
    requested: i64,
    c: &port::BatchCounters,
) -> PyResult<()> {
    d.set_item(intern!(py, "requested"), requested)?;
    d.set_item(intern!(py, "probed"), c.probed)?;
    d.set_item(intern!(py, "refreshed"), c.refreshed)?;
    d.set_item(intern!(py, "authenticated"), c.authenticated)?;
    d.set_item(intern!(py, "eligible"), c.eligible)?;
    d.set_item(intern!(py, "capability_probed"), c.capability_probed)?;
    d.set_item(intern!(py, "capability_unknown"), c.capability_unknown)?;
    d.set_item(intern!(py, "attempted"), c.attempted)?;
    d.set_item(intern!(py, "completed"), c.completed)?;
    d.set_item(intern!(py, "trial_ineligible"), c.trial_ineligible)?;
    d.set_item(intern!(py, "card_only"), c.card_only)?;
    d.set_item(intern!(py, "approve_blocked"), c.approve_blocked)?;
    d.set_item(intern!(py, "link_ready"), c.link_ready)?;
    d.set_item(intern!(py, "qr_ready"), c.qr_ready)?;
    d.set_item(intern!(py, "terminal"), c.terminal)?;
    d.set_item(intern!(py, "failed"), c.failed)?;
    d.set_item(intern!(py, "cancelled"), c.cancelled)?;
    d.set_item(intern!(py, "unknown"), c.unknown)?;
    d.set_item(
        intern!(py, "reconciliation_required"),
        c.reconciliation_required,
    )?;
    d.set_item(intern!(py, "timed_out"), c.timed_out)?;
    d.set_item(intern!(py, "retryable"), c.retryable)?;
    Ok(())
}

/// `batch_counts`.
#[pyfunction]
#[pyo3(name = "batch_counts", signature = (results, requested))]
fn batch_counts(
    py: Python<'_>,
    results: &Bound<'_, PyAny>,
    requested: i64,
) -> PyResult<Py<PyAny>> {
    let keys = BatchKeys::new(py);
    let mut acc = port::BatchCounters::default();
    for item_res in results.try_iter()? {
        let item = item_res?;
        let row = item.cast::<PyDict>()?;
        record_py_row(row, &keys, &mut acc);
    }
    let out = PyDict::new(py);
    fill_counts_dict(py, &out, requested, &acc)?;
    Ok(out.into_any().unbind())
}

struct CellAcc {
    name: String,
    row_count: i64,
    countries: Vec<(String, i64)>,
    country_idx: HashMap<String, usize>,
    counts: port::BatchCounters,
}

impl CellAcc {
    fn new(name: String) -> Self {
        Self {
            name,
            row_count: 0,
            countries: Vec::new(),
            country_idx: HashMap::new(),
            counts: port::BatchCounters::default(),
        }
    }

    fn add_country(&mut self, country: String) {
        if let Some(&idx) = self.country_idx.get(&country) {
            self.countries[idx].1 += 1;
        } else {
            let idx = self.countries.len();
            self.country_idx.insert(country.clone(), idx);
            self.countries.push((country, 1));
        }
    }
}

/// `matrix_summary`.
#[pyfunction]
#[pyo3(name = "matrix_summary", signature = (results, cells))]
fn matrix_summary(
    py: Python<'_>,
    results: &Bound<'_, PyAny>,
    cells: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let k_name = intern!(py, "name");
    let k_matrix_cell = intern!(py, "matrix_cell");
    let k_reg_country = intern!(py, "registration_country");
    let k_reg_countries = intern!(py, "registration_countries");

    let mut accs: Vec<CellAcc> = Vec::new();
    let mut name_idx: HashMap<String, usize> = HashMap::new();

    for cell_res in cells.try_iter()? {
        let cell_any = cell_res?;
        let cell = cell_any.cast::<PyDict>()?;
        let name = str_or_empty_opt(dict_get(cell, k_name));
        if !name_idx.contains_key(&name) {
            let idx = accs.len();
            name_idx.insert(name.clone(), idx);
            accs.push(CellAcc::new(name));
        }
    }
    if accs.is_empty() {
        name_idx.insert("default".to_string(), 0);
        accs.push(CellAcc::new("default".to_string()));
    }

    let keys = BatchKeys::new(py);
    for item_res in results.try_iter()? {
        let item = item_res?;
        let row = item.cast::<PyDict>()?;
        let raw_mc = dict_get(row, k_matrix_cell);
        let mc_name_for_append = str_or_empty_opt(raw_mc.clone());
        if !mc_name_for_append.is_empty() && !name_idx.contains_key(&mc_name_for_append) {
            let idx = accs.len();
            name_idx.insert(mc_name_for_append.clone(), idx);
            accs.push(CellAcc::new(mc_name_for_append));
        }
        // Match Python `row.get("matrix_cell") == name` (name is always a `str`).
        if let Some(mc_val) = raw_mc
            && let Ok(mc_exact) = mc_val.extract::<String>()
            && let Some(&idx) = name_idx.get(&mc_exact)
        {
            let cell = &mut accs[idx];
            cell.row_count += 1;
            let country_str = str_or_empty_opt(dict_get(row, k_reg_country));
            let country = if country_str.is_empty() {
                "unknown".to_string()
            } else {
                country_str
            };
            cell.add_country(country);
            record_py_row(row, &keys, &mut cell.counts);
        }
    }

    let mut out_rows = Vec::with_capacity(accs.len());
    for cell in &accs {
        let d = PyDict::new(py);
        d.set_item(k_name, &cell.name)?;
        let cdict = PyDict::new(py);
        for (country, cnt) in &cell.countries {
            cdict.set_item(country, *cnt)?;
        }
        d.set_item(k_reg_countries, cdict)?;
        fill_counts_dict(py, &d, cell.row_count, &cell.counts)?;
        out_rows.push(d.into_any().unbind());
    }
    Ok(PyList::new(py, out_rows)?.into_any().unbind())
}

fn canonical_sanitize_py(
    py: Python<'_>,
    value: &Bound<'_, PyAny>,
    key: &str,
    path: &str,
    policy: &port::CompiledReportPolicy,
    mapping_abc: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let lowered = key.to_lowercase();
    let current_path: Cow<'_, str> = if path.is_empty() {
        Cow::Borrowed(&lowered)
    } else {
        Cow::Owned(format!("{path}.{lowered}"))
    };
    if policy.is_canonical_key_sensitive(&lowered, path) {
        if value.is_none() {
            return Ok(value.clone().unbind());
        }
        if let Ok(s) = value.cast::<PyString>()
            && s.len().unwrap_or(1) == 0
        {
            return Ok(value.clone().unbind());
        }
        return Ok(PyString::new(py, &policy.redacted).into_any().unbind());
    }
    if let Ok(d) = value.cast::<PyDict>() {
        let out = PyDict::new(py);
        for (k, v) in d.iter() {
            let ks = k.str()?.to_string_lossy().into_owned();
            let sv = canonical_sanitize_py(py, &v, &ks, &current_path, policy, mapping_abc)?;
            out.set_item(ks, sv)?;
        }
        return Ok(out.into_any().unbind());
    }
    if let Ok(lst) = value.cast::<PyList>() {
        let mut out = Vec::with_capacity(lst.len());
        for item in lst.iter() {
            out.push(canonical_sanitize_py(
                py,
                &item,
                "",
                path,
                policy,
                mapping_abc,
            )?);
        }
        return Ok(PyList::new(py, out)?.into_any().unbind());
    }
    if let Ok(tup) = value.cast::<PyTuple>() {
        let mut out = Vec::with_capacity(tup.len());
        for item in tup.iter() {
            out.push(canonical_sanitize_py(
                py,
                &item,
                "",
                path,
                policy,
                mapping_abc,
            )?);
        }
        return Ok(PyList::new(py, out)?.into_any().unbind());
    }
    if value.is_none()
        || value.is_instance_of::<PyBool>()
        || value.is_instance_of::<PyInt>()
        || value.is_instance_of::<PyFloat>()
    {
        return Ok(value.clone().unbind());
    }
    if let Ok(s) = value.cast::<PyString>() {
        if let Ok(text) = s.to_cow() {
            return match policy.sanitize_str(&text) {
                Cow::Borrowed(_) => Ok(value.clone().unbind()),
                Cow::Owned(redacted) => Ok(PyString::new(py, &redacted).into_any().unbind()),
            };
        }
        let owned = s.to_string_lossy();
        return match policy.sanitize_str(&owned) {
            Cow::Borrowed(_) => Ok(value.clone().unbind()),
            Cow::Owned(redacted) => Ok(PyString::new(py, &redacted).into_any().unbind()),
        };
    }
    if value.is_instance_of::<PyBaseException>() {
        let text = value.str()?.to_string_lossy().into_owned();
        let redacted = policy.sanitize_str(&text);
        return Ok(PyString::new(py, &redacted).into_any().unbind());
    }
    if value.is_instance(mapping_abc)? {
        let out = PyDict::new(py);
        let items = value.call_method0(intern!(py, "items"))?;
        for pair_res in items.try_iter()? {
            let pair = pair_res?;
            let k = pair.get_item(0)?;
            let v = pair.get_item(1)?;
            let ks = k.str()?.to_string_lossy().into_owned();
            let sv = canonical_sanitize_py(py, &v, &ks, &current_path, policy, mapping_abc)?;
            out.set_item(ks, sv)?;
        }
        return Ok(out.into_any().unbind());
    }
    Ok(value.clone().unbind())
}

fn sanitize_report_inner(
    py: Python<'_>,
    value: &Bound<'_, PyAny>,
    key: &str,
    policy: &port::CompiledReportPolicy,
    mapping_abc: &Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    let lowered = key.to_lowercase();
    if port::CompiledReportPolicy::is_report_key_blocked(&lowered) {
        return Ok(py.None());
    }
    if let Ok(d) = value.cast::<PyDict>() {
        let out = PyDict::new(py);
        for (item_key, item_value) in d.iter() {
            let ks = if let Ok(s) = item_key.cast::<PyString>()
                && let Ok(t) = s.to_cow()
            {
                t
            } else {
                Cow::Owned(item_key.str()?.to_string_lossy().into_owned())
            };
            let sanitized = sanitize_report_inner(py, &item_value, &ks, policy, mapping_abc)?;
            if !sanitized.is_none(py) {
                out.set_item(&item_key, sanitized)?;
            }
        }
        return Ok(out.into_any().unbind());
    }
    if let Ok(lst) = value.cast::<PyList>() {
        let mut out = Vec::with_capacity(lst.len());
        for item in lst.iter() {
            out.push(sanitize_report_inner(py, &item, "", policy, mapping_abc)?);
        }
        return Ok(PyList::new(py, out)?.into_any().unbind());
    }
    canonical_sanitize_py(py, value, key, "", policy, mapping_abc)
}

/// `sanitize_report_value`.
#[pyfunction]
#[pyo3(name = "sanitize_report_value", signature = (value, key=""))]
fn sanitize_report_value(
    py: Python<'_>,
    value: &Bound<'_, PyAny>,
    key: &str,
) -> PyResult<Py<PyAny>> {
    let policy = port::compiled_policy().map_err(error)?;
    let mapping_abc = py.import("collections.abc")?.getattr("Mapping")?;
    sanitize_report_inner(py, value, key, policy, &mapping_abc)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "batch_report_parse")?;
    sub.add_function(wrap_pyfunction!(safe_batch_id, &sub)?)?;
    sub.add_function(wrap_pyfunction!(account_ref, &sub)?)?;
    sub.add_function(wrap_pyfunction!(batch_counts, &sub)?)?;
    sub.add_function(wrap_pyfunction!(matrix_summary, &sub)?)?;
    sub.add_function(wrap_pyfunction!(sanitize_report_value, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
