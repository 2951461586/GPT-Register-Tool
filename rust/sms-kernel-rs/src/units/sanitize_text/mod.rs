//! PyO3 bindings for `sanitize-text-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn sanitize_text_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::sanitize_text(value)?;
    Ok(out)
}

/// `sanitize_text`.
#[pyfunction]
#[pyo3(name = "sanitize_text", signature = (value))]
fn sanitize_text(value: Bound<'_, PyAny>) -> PyResult<String> {
    sanitize_text_inner(value).map_err(error)
}

fn sanitize_log_text_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::sanitize_log_text(value)?;
    Ok(out)
}

/// `sanitize_log_text`.
#[pyfunction]
#[pyo3(name = "sanitize_log_text", signature = (value))]
fn sanitize_log_text(value: Bound<'_, PyAny>) -> PyResult<String> {
    sanitize_log_text_inner(value).map_err(error)
}

fn sanitize_inner(
    value: Bound<'_, PyAny>,
    key: Option<String>,
    path: Option<String>,
) -> Result<serde_json::Value, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::sanitize(value, key, path)?;
    Ok(out)
}

/// `sanitize`.
#[pyfunction]
#[pyo3(name = "sanitize", signature = (value, *, key=None, path=None))]
fn sanitize(
    py: Python<'_>,
    value: Bound<'_, PyAny>,
    key: Option<String>,
    path: Option<String>,
) -> PyResult<Py<PyAny>> {
    sanitize_inner(value, key, path)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

/// `sanitize_command_args`.
#[pyfunction]
#[pyo3(name = "sanitize_command_args", signature = (args))]
fn sanitize_command_args(args: Vec<String>) -> PyResult<Vec<String>> {
    port::sanitize_command_args(args).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "sanitize_text")?;
    sub.add_function(wrap_pyfunction!(sanitize_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(sanitize_log_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(sanitize, &sub)?)?;
    sub.add_function(wrap_pyfunction!(sanitize_command_args, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
