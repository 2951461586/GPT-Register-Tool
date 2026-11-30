//! PyO3 bindings for `codex-oauth-jwt-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _jwt_segment_inner(segment: String) -> Result<serde_json::Value, String> {
    let out = port::_jwt_segment(segment)?;
    Ok(out)
}

/// `_jwt_segment`.
#[pyfunction]
#[pyo3(name = "_jwt_segment", signature = (segment))]
fn _jwt_segment(py: Python<'_>, segment: String) -> PyResult<Py<PyAny>> {
    _jwt_segment_inner(segment)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn _safe_url_inner(url: String) -> Result<String, String> {
    let out = port::_safe_url(url)?;
    Ok(out)
}

/// `_safe_url`.
#[pyfunction]
#[pyo3(name = "_safe_url", signature = (url))]
fn _safe_url(url: String) -> PyResult<String> {
    _safe_url_inner(url).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "codex_oauth_jwt")?;
    sub.add_function(wrap_pyfunction!(_jwt_segment, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_safe_url, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
