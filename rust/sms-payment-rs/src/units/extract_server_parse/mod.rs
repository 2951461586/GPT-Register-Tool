//! PyO3 bindings for `extract-server-parse-rs`.

#![allow(clippy::too_many_arguments)]
#![forbid(unsafe_code)]

use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::pyerr::error;

pub mod port;

fn _validate_api_base_inner(api_base: String) -> Result<bool, String> {
    port::_validate_api_base(api_base)
}

/// `_validate_api_base`.
#[pyfunction]
#[pyo3(name = "_validate_api_base", signature = (api_base))]
fn _validate_api_base(api_base: String) -> PyResult<bool> {
    _validate_api_base_inner(api_base).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_scrub_secret_text", signature = (text, *, cdk = None, access_token = None))]
fn _scrub_secret_text(
    text: Option<String>,
    cdk: Option<String>,
    access_token: Option<String>,
) -> PyResult<String> {
    port::_scrub_secret_text(text, cdk, access_token).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_parse_server_body", signature = (method, status_code, raw_body, *, cdk = "", access_token = ""))]
fn _parse_server_body(
    py: Python<'_>,
    method: String,
    status_code: i64,
    raw_body: Bound<'_, PyAny>,
    cdk: &str,
    access_token: &str,
) -> PyResult<Py<PyAny>> {
    let body = if let Ok(raw_s) = raw_body.extract::<String>() {
        port::RawServerBody::JsonText(raw_s)
    } else if raw_body.is_instance_of::<PyDict>() {
        let converted = crate::pyconv::from_py(&raw_body).map_err(error)?;
        port::RawServerBody::Parsed(converted)
    } else {
        port::RawServerBody::Other
    };
    let out = port::parse_server_body_impl(&method, status_code, body, cdk, access_token)
        .map_err(error)?;
    crate::pyconv::to_py(py, &out)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "extract_server_parse")?;
    sub.add_function(wrap_pyfunction!(_validate_api_base, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_scrub_secret_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_server_body, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
