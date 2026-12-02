//! PyO3 bindings for `cfworker-html-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _strip_leading_css_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_strip_leading_css(value)?;
    Ok(out)
}

/// `_strip_leading_css`.
#[pyfunction]
#[pyo3(name = "_strip_leading_css", signature = (value))]
fn _strip_leading_css(value: Bound<'_, PyAny>) -> PyResult<String> {
    _strip_leading_css_inner(value).map_err(error)
}

fn _display_text_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_display_text(value)?;
    Ok(out)
}

/// `_display_text`.
#[pyfunction]
#[pyo3(name = "_display_text", signature = (value))]
fn _display_text(value: Bound<'_, PyAny>) -> PyResult<String> {
    _display_text_inner(value).map_err(error)
}

fn _extract_emails_inner(data: Bound<'_, PyAny>, domain: String) -> Result<Vec<String>, String> {
    let data: serde_json::Value = crate::pyconv::FromPy::from_py(&data)?;
    let out = port::_extract_emails(data, domain)?;
    Ok(out)
}

/// `_extract_emails`.
#[pyfunction]
#[pyo3(name = "_extract_emails", signature = (data, domain=String::from("")))]
fn _extract_emails(data: Bound<'_, PyAny>, domain: String) -> PyResult<Vec<String>> {
    _extract_emails_inner(data, domain).map_err(error)
}

/// `_decode_rfc822_body`.
#[pyfunction]
#[pyo3(name = "_decode_rfc822_body", signature = (raw))]
fn _decode_rfc822_body(raw: String) -> PyResult<Option<String>> {
    crate::units::imap_rfc822_parse::port::decode_rfc822_body(raw).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "cfworker_html")?;
    sub.add_function(wrap_pyfunction!(_strip_leading_css, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_display_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_extract_emails, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_decode_rfc822_body, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
