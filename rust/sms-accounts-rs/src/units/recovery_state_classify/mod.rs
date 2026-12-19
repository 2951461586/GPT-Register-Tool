//! PyO3 bindings for `recovery-state-classify-rs`.

#![allow(clippy::too_many_arguments)]
#![forbid(unsafe_code)]

use pyo3::prelude::*;
use pyo3::types::PyDict;
use serde_json::{Map, Value};

use crate::pyerr::error;

pub mod port;

fn extract_relevant_account_fields(obj: &Bound<'_, PyAny>) -> Result<Value, String> {
    let Ok(dict) = obj.cast::<PyDict>() else {
        return Ok(Value::Null);
    };
    let mut map = Map::new();
    for key in [
        "status",
        "error",
        "account_scan_status",
        "terminal_failure",
        "raw_json",
    ] {
        if let Ok(Some(val)) = dict.get_item(key) {
            map.insert(key.to_string(), crate::pyconv::from_py(&val)?);
        }
    }
    Ok(Value::Object(map))
}

#[pyfunction]
#[pyo3(name = "is_permanently_deactivated", signature = (account))]
fn is_permanently_deactivated(account: Bound<'_, PyAny>) -> PyResult<bool> {
    let filtered = extract_relevant_account_fields(&account).map_err(error)?;
    port::is_permanently_deactivated(filtered).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_is_pre_otp_proxy_retryable", signature = (result))]
fn is_pre_otp_proxy_retryable(result: Bound<'_, PyAny>) -> PyResult<bool> {
    if !result.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let val = crate::pyconv::from_py(&result).map_err(error)?;
    port::is_pre_otp_proxy_retryable(val).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_relogin_spent_email_code", signature = (relogin))]
fn relogin_spent_email_code(relogin: Bound<'_, PyAny>) -> PyResult<bool> {
    if !relogin.is_instance_of::<PyDict>() {
        return Ok(false);
    }
    let val = crate::pyconv::from_py(&relogin).map_err(error)?;
    port::relogin_spent_email_code(val).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_relogin_failure_shape", signature = (relogin))]
fn relogin_failure_shape(relogin: Bound<'_, PyAny>) -> PyResult<String> {
    let val = if relogin.is_instance_of::<PyDict>() {
        crate::pyconv::from_py(&relogin).map_err(error)?
    } else {
        Value::Null
    };
    port::relogin_failure_shape(val).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "recovery_state_classify")?;
    sub.add_function(wrap_pyfunction!(is_permanently_deactivated, &sub)?)?;
    sub.add_function(wrap_pyfunction!(is_pre_otp_proxy_retryable, &sub)?)?;
    sub.add_function(wrap_pyfunction!(relogin_spent_email_code, &sub)?)?;
    sub.add_function(wrap_pyfunction!(relogin_failure_shape, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
