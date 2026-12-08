//! PyO3 bindings for `auth-headers-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn _browser_version_inner(impersonate: String) -> Result<String, String> {
    let out = port::_browser_version(impersonate)?;
    Ok(out)
}

/// `_browser_version`.
#[pyfunction]
#[pyo3(name = "_browser_version", signature = (impersonate))]
fn _browser_version(impersonate: String) -> PyResult<String> {
    _browser_version_inner(impersonate).map_err(error)
}

fn _full_version_list_inner(sec_ch_ua: String, full_version: String) -> Result<String, String> {
    let out = port::_full_version_list(sec_ch_ua, full_version)?;
    Ok(out)
}

/// `_full_version_list`.
#[pyfunction]
#[pyo3(name = "_full_version_list", signature = (sec_ch_ua, full_version=String::from("")))]
fn _full_version_list(sec_ch_ua: String, full_version: String) -> PyResult<String> {
    _full_version_list_inner(sec_ch_ua, full_version).map_err(error)
}

fn accept_encoding_for_inner(impersonate: String) -> Result<String, String> {
    let out = port::accept_encoding_for(impersonate)?;
    Ok(out)
}

/// `accept_encoding_for`.
#[pyfunction]
#[pyo3(name = "accept_encoding_for", signature = (impersonate))]
fn accept_encoding_for(impersonate: String) -> PyResult<String> {
    accept_encoding_for_inner(impersonate).map_err(error)
}

fn origin_from_referer_inner(referer: String) -> Result<String, String> {
    let out = port::origin_from_referer(referer)?;
    Ok(out)
}

/// `origin_from_referer`.
#[pyfunction]
#[pyo3(name = "origin_from_referer", signature = (referer=String::from("")))]
fn origin_from_referer(referer: String) -> PyResult<String> {
    origin_from_referer_inner(referer).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_extract_chatgpt_client_version", signature = (html = None))]
fn _extract_chatgpt_client_version(py: Python<'_>, html: Option<String>) -> PyResult<String> {
    let raw = html.unwrap_or_default();
    Ok(py.detach(|| port::extract_chatgpt_client_version_str(&raw)))
}

#[pyfunction]
#[pyo3(name = "validate_protocol_fingerprint", signature = (fingerprint))]
fn validate_protocol_fingerprint(fingerprint: Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let val = crate::pyconv::from_py(&fingerprint).map_err(error)?;
    port::validate_protocol_fingerprint(val).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "auth_headers")?;
    sub.add_function(wrap_pyfunction!(_browser_version, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_full_version_list, &sub)?)?;
    sub.add_function(wrap_pyfunction!(accept_encoding_for, &sub)?)?;
    sub.add_function(wrap_pyfunction!(origin_from_referer, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_extract_chatgpt_client_version, &sub)?)?;
    sub.add_function(wrap_pyfunction!(validate_protocol_fingerprint, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
