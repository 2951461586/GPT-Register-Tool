//! PyO3 bindings for `proxy-edge-probe-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn classify_edge_response_inner(
    status_code: Bound<'_, PyAny>,
    body: Option<String>,
    headers: Option<Bound<'_, PyAny>>,
) -> Result<String, String> {
    let status_code: serde_json::Value = crate::pyconv::FromPy::from_py(&status_code)?;
    let headers: Option<serde_json::Value> = match &headers {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    port::classify_edge_response(status_code, body, headers)
}

/// `classify_edge_response`.
#[pyfunction]
#[pyo3(name = "classify_edge_response", signature = (status_code, body=None, headers=None))]
fn classify_edge_response(
    status_code: Bound<'_, PyAny>,
    body: Option<String>,
    headers: Option<Bound<'_, PyAny>>,
) -> PyResult<String> {
    classify_edge_response_inner(status_code, body, headers).map_err(error)
}

fn classify_edge_challenge_inner(
    status_code: Bound<'_, PyAny>,
    body: Option<String>,
    headers: Option<Bound<'_, PyAny>>,
) -> Result<String, String> {
    if let Ok(code_int) = status_code.extract::<i64>()
        && code_int != 403
        && code_int != 429
    {
        return Ok("unknown".to_string());
    }
    let status_val: serde_json::Value = crate::pyconv::FromPy::from_py(&status_code)?;
    let headers_val: Option<serde_json::Value> = match &headers {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    port::classify_edge_challenge(status_val, body, headers_val)
}

/// `classify_edge_challenge`.
#[pyfunction]
#[pyo3(name = "classify_edge_challenge", signature = (status_code, body=None, headers=None))]
fn classify_edge_challenge(
    status_code: Bound<'_, PyAny>,
    body: Option<String>,
    headers: Option<Bound<'_, PyAny>>,
) -> PyResult<String> {
    classify_edge_challenge_inner(status_code, body, headers).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "proxy_edge_probe")?;
    sub.add_function(wrap_pyfunction!(classify_edge_response, &sub)?)?;
    sub.add_function(wrap_pyfunction!(classify_edge_challenge, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
