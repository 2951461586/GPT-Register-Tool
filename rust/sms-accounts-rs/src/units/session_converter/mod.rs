//! PyO3 bindings for `session-converter-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn parse_jwt_payload_inner(token: Bound<'_, PyAny>) -> Result<serde_json::Value, String> {
    let token: serde_json::Value = crate::pyconv::FromPy::from_py(&token)?;
    let out = port::parse_jwt_payload(token)?;
    Ok(out)
}

/// `parse_jwt_payload`.
#[pyfunction]
#[pyo3(name = "parse_jwt_payload", signature = (token))]
fn parse_jwt_payload(py: Python<'_>, token: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    parse_jwt_payload_inner(token)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn collect_session_like_objects_inner(
    value: Bound<'_, PyAny>,
    source_name: Option<Bound<'_, PyAny>>,
) -> Result<serde_json::Value, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let source_name: Option<serde_json::Value> = match &source_name {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    let out = port::collect_session_like_objects(value, source_name)?;
    Ok(out)
}

/// `collect_session_like_objects`.
#[pyfunction]
#[pyo3(name = "collect_session_like_objects", signature = (value, source_name=None))]
fn collect_session_like_objects(
    py: Python<'_>,
    value: Bound<'_, PyAny>,
    source_name: Option<Bound<'_, PyAny>>,
) -> PyResult<Py<PyAny>> {
    collect_session_like_objects_inner(value, source_name)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

/// `convert_sessions_json`.
#[pyfunction]
#[pyo3(
    name = "convert_sessions_json",
    signature = (raw_json, fmt = "sub2api", now_iso = "", source_name = "pasted-json", now_unix = 0)
)]
fn convert_sessions_json(
    py: Python<'_>,
    raw_json: &str,
    fmt: &str,
    now_iso: &str,
    source_name: &str,
    now_unix: i64,
) -> PyResult<Option<String>> {
    py.detach(|| port::convert_sessions_json(raw_json, fmt, now_iso, source_name, now_unix))
        .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "session_converter")?;
    sub.add_function(wrap_pyfunction!(parse_jwt_payload, &sub)?)?;
    sub.add_function(wrap_pyfunction!(collect_session_like_objects, &sub)?)?;
    sub.add_function(wrap_pyfunction!(convert_sessions_json, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
