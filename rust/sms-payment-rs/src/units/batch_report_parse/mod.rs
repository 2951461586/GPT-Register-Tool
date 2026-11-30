//! PyO3 bindings for `batch-report-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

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

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "batch_report_parse")?;
    sub.add_function(wrap_pyfunction!(safe_batch_id, &sub)?)?;
    sub.add_function(wrap_pyfunction!(account_ref, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
