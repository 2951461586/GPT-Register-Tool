//! PyO3 bindings for `session-converter-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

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

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "session_converter")?;
    sub.add_function(wrap_pyfunction!(parse_jwt_payload, &sub)?)?;
    sub.add_function(wrap_pyfunction!(collect_session_like_objects, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
