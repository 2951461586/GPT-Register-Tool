//! PyO3 bindings for `error-classification-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn classify_error_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::classify_error(value)?;
    Ok(out)
}

/// `classify_error`.
#[pyfunction]
#[pyo3(name = "classify_error", signature = (value))]
fn classify_error(value: Bound<'_, PyAny>) -> PyResult<String> {
    classify_error_inner(value).map_err(error)
}

fn is_terminal_registration_error_inner(value: Bound<'_, PyAny>) -> Result<bool, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::is_terminal_registration_error(value)?;
    Ok(out)
}

/// `is_terminal_registration_error`.
#[pyfunction]
#[pyo3(name = "is_terminal_registration_error", signature = (value))]
fn is_terminal_registration_error(value: Bound<'_, PyAny>) -> PyResult<bool> {
    is_terminal_registration_error_inner(value).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "error_classification")?;
    sub.add_function(wrap_pyfunction!(classify_error, &sub)?)?;
    sub.add_function(wrap_pyfunction!(is_terminal_registration_error, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
