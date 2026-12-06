//! PyO3 bindings for `normalize-proxy-url-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn normalize_proxy_url_inner(
    proxy: Option<String>,
    default_scheme: String,
) -> Result<String, String> {
    let out = port::normalize_proxy_url(proxy, default_scheme)?;
    Ok(out)
}

/// `normalize_proxy_url`.
#[pyfunction]
#[pyo3(name = "normalize_proxy_url", signature = (proxy, default_scheme=String::from("http")))]
fn normalize_proxy_url(proxy: Option<String>, default_scheme: String) -> PyResult<String> {
    normalize_proxy_url_inner(proxy, default_scheme).map_err(error)
}

fn redact_proxy_url_inner(
    proxy: Option<String>,
    empty_placeholder: String,
) -> Result<String, String> {
    let out = port::redact_proxy_url(proxy, empty_placeholder)?;
    Ok(out)
}

/// `redact_proxy_url`.
#[pyfunction]
#[pyo3(name = "redact_proxy_url", signature = (proxy, empty_placeholder=String::from("DIRECT")))]
fn redact_proxy_url(proxy: Option<String>, empty_placeholder: String) -> PyResult<String> {
    redact_proxy_url_inner(proxy, empty_placeholder).map_err(error)
}

fn strip_session_id_inner(proxy: String) -> Result<String, String> {
    let out = port::strip_session_id(proxy)?;
    Ok(out)
}

/// `strip_session_id`.
#[pyfunction]
#[pyo3(name = "strip_session_id", signature = (proxy))]
fn strip_session_id(proxy: String) -> PyResult<String> {
    strip_session_id_inner(proxy).map_err(error)
}

fn infer_proxy_country_inner(proxy: String) -> Result<String, String> {
    let out = port::infer_proxy_country(proxy)?;
    Ok(out)
}

/// `infer_proxy_country`.
#[pyfunction]
#[pyo3(name = "infer_proxy_country", signature = (proxy))]
fn infer_proxy_country(proxy: String) -> PyResult<String> {
    infer_proxy_country_inner(proxy).map_err(error)
}

fn _mask_credentials_inner(value: String) -> Result<String, String> {
    let out = port::_mask_credentials(value)?;
    Ok(out)
}

/// `_mask_credentials`.
#[pyfunction]
#[pyo3(name = "_mask_credentials", signature = (value))]
fn _mask_credentials(value: String) -> PyResult<String> {
    _mask_credentials_inner(value).map_err(error)
}

fn redact_proxy_text_inner(value: Option<String>, proxy: Option<String>) -> Result<String, String> {
    let out = port::redact_proxy_text(value, proxy)?;
    Ok(out)
}

/// `redact_proxy_text`.
#[pyfunction]
#[pyo3(name = "redact_proxy_text", signature = (value, proxy=None))]
fn redact_proxy_text(value: Option<String>, proxy: Option<String>) -> PyResult<String> {
    redact_proxy_text_inner(value, proxy).map_err(error)
}

fn retarget_region_inner(proxy: String, iso_code: String) -> Result<String, String> {
    let out = port::retarget_region(proxy, iso_code)?;
    Ok(out)
}

/// `retarget_region`.
#[pyfunction]
#[pyo3(name = "retarget_region", signature = (proxy, iso_code))]
fn retarget_region(proxy: String, iso_code: String) -> PyResult<String> {
    retarget_region_inner(proxy, iso_code).map_err(error)
}

fn infer_region_inner(proxy: String) -> Result<String, String> {
    let out = port::infer_region(proxy)?;
    Ok(out)
}

/// `infer_region`.
#[pyfunction]
#[pyo3(name = "infer_region", signature = (proxy))]
fn infer_region(proxy: String) -> PyResult<String> {
    infer_region_inner(proxy).map_err(error)
}

/// `parse_proxy` returning `(host, port, username, password, scheme, raw)` or `None`.
#[pyfunction]
#[pyo3(name = "parse_proxy", signature = (raw, default_scheme=String::from("http")))]
fn parse_proxy(raw: Option<String>, default_scheme: String) -> PyResult<Option<port::ProxyTuple>> {
    port::parse_proxy_tuple(raw, default_scheme).map_err(error)
}

/// `parse_proxy_list` returning deduplicated tuples `(host, port, username, password, scheme, raw)`.
#[pyfunction]
#[pyo3(name = "parse_proxy_list", signature = (items, default_scheme=String::from("http")))]
fn parse_proxy_list(items: Vec<String>, default_scheme: String) -> PyResult<Vec<port::ProxyTuple>> {
    port::parse_proxy_list_tuples(items, default_scheme).map_err(error)
}

/// `rotate_session` with caller-supplied OS entropy bytes.
#[pyfunction]
#[pyo3(name = "rotate_session", signature = (proxy, iso_code=String::from(""), entropy=Vec::new()))]
fn rotate_session(proxy: String, iso_code: String, entropy: Vec<u8>) -> PyResult<String> {
    port::rotate_session(proxy, iso_code, entropy).map_err(error)
}

/// `normalize_proxy_url_batch`.
#[pyfunction]
#[pyo3(name = "normalize_proxy_url_batch", signature = (items, default_scheme=String::from("http")))]
fn normalize_proxy_url_batch(
    py: Python<'_>,
    items: Vec<String>,
    default_scheme: String,
) -> PyResult<Vec<String>> {
    py.detach(|| port::normalize_proxy_url_batch(items, default_scheme))
        .map_err(error)
}

/// `proxy_endpoints_batch`.
#[pyfunction]
#[pyo3(name = "proxy_endpoints_batch", signature = (items))]
fn proxy_endpoints_batch(
    py: Python<'_>,
    items: Vec<String>,
) -> PyResult<(Vec<String>, Vec<String>)> {
    py.detach(|| port::proxy_endpoints_batch(items))
        .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "normalize_proxy_url")?;
    sub.add_function(wrap_pyfunction!(normalize_proxy_url, &sub)?)?;
    sub.add_function(wrap_pyfunction!(redact_proxy_url, &sub)?)?;
    sub.add_function(wrap_pyfunction!(strip_session_id, &sub)?)?;
    sub.add_function(wrap_pyfunction!(infer_proxy_country, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_mask_credentials, &sub)?)?;
    sub.add_function(wrap_pyfunction!(redact_proxy_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(retarget_region, &sub)?)?;
    sub.add_function(wrap_pyfunction!(infer_region, &sub)?)?;
    sub.add_function(wrap_pyfunction!(parse_proxy, &sub)?)?;
    sub.add_function(wrap_pyfunction!(parse_proxy_list, &sub)?)?;
    sub.add_function(wrap_pyfunction!(rotate_session, &sub)?)?;
    sub.add_function(wrap_pyfunction!(normalize_proxy_url_batch, &sub)?)?;
    sub.add_function(wrap_pyfunction!(proxy_endpoints_batch, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
