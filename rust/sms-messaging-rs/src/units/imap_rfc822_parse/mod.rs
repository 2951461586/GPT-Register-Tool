//! PyO3 bindings for `imap-rfc822-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

pub mod port;

/// `_decode_header_text`.
#[pyfunction]
#[pyo3(name = "_decode_header_text", signature = (value))]
fn _decode_header_text(py: Python<'_>, value: String) -> Option<String> {
    py.detach(move || port::_decode_header_text(value))
}

/// `_select_imap_folders`.
#[pyfunction]
#[pyo3(name = "_select_imap_folders", signature = (raw_lines, configured))]
fn _select_imap_folders(
    py: Python<'_>,
    raw_lines: Vec<String>,
    configured: Vec<String>,
) -> Vec<String> {
    py.detach(move || port::_select_imap_folders(raw_lines, configured))
}

/// `_parse_imap_rfc822`.
#[pyfunction]
#[pyo3(name = "_parse_imap_rfc822", signature = (raw_bytes))]
fn _parse_imap_rfc822(py: Python<'_>, raw_bytes: Vec<u8>) -> PyResult<Py<PyAny>> {
    match py.detach(move || port::_parse_imap_rfc822(raw_bytes)) {
        Some(v) => crate::pyconv::ToPy::to_py(&v, py),
        None => Ok(py.None()),
    }
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "imap_rfc822_parse")?;
    sub.add_function(wrap_pyfunction!(_decode_header_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_select_imap_folders, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_imap_rfc822, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
