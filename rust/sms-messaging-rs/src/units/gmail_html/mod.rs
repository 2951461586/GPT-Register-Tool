//! PyO3 bindings for `gmail-html-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _html_to_text_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_html_to_text(value)?;
    Ok(out)
}

/// `_html_to_text`.
#[pyfunction]
#[pyo3(name = "_html_to_text", signature = (value))]
fn _html_to_text(value: Bound<'_, PyAny>) -> PyResult<String> {
    _html_to_text_inner(value).map_err(error)
}

fn _parse_proxy_url_inner(proxy: Bound<'_, PyAny>) -> Result<serde_json::Value, String> {
    let proxy: serde_json::Value = crate::pyconv::FromPy::from_py(&proxy)?;
    let out = port::_parse_proxy_url(proxy)?;
    Ok(out)
}

/// `_parse_proxy_url`.
#[pyfunction]
#[pyo3(name = "_parse_proxy_url", signature = (proxy))]
fn _parse_proxy_url(py: Python<'_>, proxy: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    _parse_proxy_url_inner(proxy)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "gmail_html")?;
    sub.add_function(wrap_pyfunction!(_html_to_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_proxy_url, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
