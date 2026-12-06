//! PyO3 bindings for `sanitize-text-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

/// `sanitize_text`.
#[pyfunction]
#[pyo3(name = "sanitize_text", signature = (value))]
fn sanitize_text(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    py.detach(move || port::sanitize_text(value)).map_err(error)
}

/// `sanitize_log_text`.
#[pyfunction]
#[pyo3(name = "sanitize_log_text", signature = (value))]
fn sanitize_log_text(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    py.detach(move || port::sanitize_log_text(value))
        .map_err(error)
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
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    let out = py
        .detach(move || port::sanitize(value, key, path))
        .map_err(error)?;
    crate::pyconv::ToPy::to_py(&out, py)
}

/// `sanitize_command_args`.
#[pyfunction]
#[pyo3(name = "sanitize_command_args", signature = (args))]
fn sanitize_command_args(py: Python<'_>, args: Vec<String>) -> PyResult<Vec<String>> {
    py.detach(move || port::sanitize_command_args(args))
        .map_err(error)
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
