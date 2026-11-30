//! PyO3 bindings for `account-recovery-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _redact_recovery_error_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_redact_recovery_error(value)?;
    Ok(out)
}

/// `_redact_recovery_error`.
#[pyfunction]
#[pyo3(name = "_redact_recovery_error", signature = (value))]
fn _redact_recovery_error(value: Bound<'_, PyAny>) -> PyResult<String> {
    _redact_recovery_error_inner(value).map_err(error)
}

fn _relogin_failure_quota_status_inner(relogin: Bound<'_, PyAny>) -> Result<String, String> {
    let relogin: serde_json::Value = crate::pyconv::FromPy::from_py(&relogin)?;
    let out = port::_relogin_failure_quota_status(relogin)?;
    Ok(out)
}

/// `_relogin_failure_quota_status`.
#[pyfunction]
#[pyo3(name = "_relogin_failure_quota_status", signature = (relogin))]
fn _relogin_failure_quota_status(relogin: Bound<'_, PyAny>) -> PyResult<String> {
    _relogin_failure_quota_status_inner(relogin).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_recovery")?;
    sub.add_function(wrap_pyfunction!(_redact_recovery_error, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_relogin_failure_quota_status, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
