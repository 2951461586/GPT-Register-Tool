//! PyO3 bindings for `account-inspection-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyMapping, PyString, PyTuple};

use crate::pyerr::error;

pub mod port;

fn decode_jwt_exp_inner(token: Bound<'_, PyAny>) -> Result<Option<f64>, String> {
    let token: serde_json::Value = crate::pyconv::FromPy::from_py(&token)?;
    let out = port::decode_jwt_exp(token)?;
    Ok(out)
}

/// `decode_jwt_exp`.
#[pyfunction]
#[pyo3(name = "decode_jwt_exp", signature = (token))]
fn decode_jwt_exp(token: Bound<'_, PyAny>) -> PyResult<Option<f64>> {
    decode_jwt_exp_inner(token).map_err(error)
}

fn mapping_get<'py>(
    obj: &Bound<'py, PyAny>,
    key: &Bound<'py, PyString>,
) -> Option<Bound<'py, PyAny>> {
    if let Ok(dict) = obj.cast::<PyDict>() {
        return dict.get_item(key).ok().flatten();
    }
    if let Ok(map) = obj.cast::<PyMapping>() {
        return map.get_item(key).ok();
    }
    None
}

fn py_opt_val(obj: Option<Bound<'_, PyAny>>) -> serde_json::Value {
    match obj {
        Some(v) => crate::pyconv::from_py(&v).unwrap_or(serde_json::Value::Null),
        None => serde_json::Value::Null,
    }
}

fn py_opt_str(obj: Option<Bound<'_, PyAny>>) -> String {
    let Some(v) = obj else {
        return String::new();
    };
    if v.is_none() || !v.is_truthy().unwrap_or(false) {
        return String::new();
    }
    if let Ok(s) = v.extract::<String>() {
        return s;
    }
    v.str()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_default()
}

/// `_partition_accounts_batch`.
#[pyfunction]
#[pyo3(name = "_partition_accounts_batch", signature = (accounts, now_ts, skew_seconds = 300))]
fn _partition_accounts_batch(
    py: Python<'_>,
    accounts: &Bound<'_, PyAny>,
    now_ts: f64,
    skew_seconds: i64,
) -> PyResult<Py<PyAny>> {
    let k_email = intern!(py, "email");
    let k_status = intern!(py, "status");
    let k_error = intern!(py, "error");
    let k_scan_status = intern!(py, "account_scan_status");
    let k_quota_status = intern!(py, "quota_status");
    let k_promo_status = intern!(py, "promotion_status");
    let k_terminal = intern!(py, "terminal_failure");
    let k_raw_json = intern!(py, "raw_json");
    let k_access_token = intern!(py, "access_token");

    let mut rows: Vec<port::AccountInspectRow> = Vec::new();
    for (idx, item) in accounts.try_iter()?.enumerate() {
        let elem = item?;
        let is_map = elem.is_instance_of::<PyDict>() || elem.cast::<PyMapping>().is_ok();
        if !is_map {
            continue;
        }
        let email = py_opt_str(mapping_get(&elem, k_email));
        if email.trim().is_empty() {
            continue;
        }
        rows.push(port::AccountInspectRow {
            index: idx,
            email,
            status: py_opt_val(mapping_get(&elem, k_status)),
            error: py_opt_val(mapping_get(&elem, k_error)),
            account_scan_status: py_opt_val(mapping_get(&elem, k_scan_status)),
            quota_status: py_opt_val(mapping_get(&elem, k_quota_status)),
            promotion_status: py_opt_val(mapping_get(&elem, k_promo_status)),
            terminal_failure: py_opt_val(mapping_get(&elem, k_terminal)),
            raw_json: py_opt_str(mapping_get(&elem, k_raw_json)),
            access_token: py_opt_val(mapping_get(&elem, k_access_token)),
        });
    }

    let partitioned = py
        .detach(|| port::_partition_accounts_batch(&rows, now_ts, skew_seconds))
        .map_err(error)?;

    let k_reason = intern!(py, "reason");
    let k_exp = intern!(py, "exp");
    let k_skipped = intern!(py, "skipped");

    let mut py_candidates = Vec::with_capacity(partitioned.candidates.len());
    for (idx, email, reason) in partitioned.candidates {
        py_candidates.push((idx, email, reason).into_pyobject(py)?.into_any().unbind());
    }

    let mut py_valid = Vec::with_capacity(partitioned.skipped_valid.len());
    for (email, exp) in partitioned.skipped_valid {
        let d = PyDict::new(py);
        d.set_item(k_email, email)?;
        d.set_item(k_status, "valid")?;
        d.set_item(k_reason, "valid_jwt")?;
        d.set_item(k_exp, exp)?;
        d.set_item(k_skipped, true)?;
        py_valid.push(d.into_any().unbind());
    }

    let mut py_deact = Vec::with_capacity(partitioned.skipped_deactivated.len());
    for (email, status, reason) in partitioned.skipped_deactivated {
        let d = PyDict::new(py);
        d.set_item(k_email, email)?;
        d.set_item(k_status, status)?;
        d.set_item(k_reason, reason)?;
        d.set_item(k_skipped, true)?;
        py_deact.push(d.into_any().unbind());
    }

    Ok(PyTuple::new(
        py,
        [
            PyList::new(py, py_candidates)?.into_any().unbind(),
            PyList::new(py, py_valid)?.into_any().unbind(),
            PyList::new(py, py_deact)?.into_any().unbind(),
        ],
    )?
    .into_any()
    .unbind())
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_inspection")?;
    sub.add_function(wrap_pyfunction!(decode_jwt_exp, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_partition_accounts_batch, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
