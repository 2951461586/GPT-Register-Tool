//! PyO3 bindings for `browser-flow-dom-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _is_openai_auth_url_inner(url: Option<String>) -> Result<bool, String> {
    let out = port::_is_openai_auth_url(url)?;
    Ok(out)
}

/// `_is_openai_auth_url`.
#[pyfunction]
#[pyo3(name = "_is_openai_auth_url", signature = (url))]
fn _is_openai_auth_url(url: Option<String>) -> PyResult<bool> {
    _is_openai_auth_url_inner(url).map_err(error)
}

fn _unexpected_identity_provider_inner(url: Option<String>) -> Result<bool, String> {
    let out = port::_unexpected_identity_provider(url)?;
    Ok(out)
}

/// `_unexpected_identity_provider`.
#[pyfunction]
#[pyo3(name = "_unexpected_identity_provider", signature = (url))]
fn _unexpected_identity_provider(url: Option<String>) -> PyResult<bool> {
    _unexpected_identity_provider_inner(url).map_err(error)
}

fn _session_context_closed_inner(value: Option<String>) -> Result<bool, String> {
    let out = port::_session_context_closed(value)?;
    Ok(out)
}

/// `_session_context_closed`.
#[pyfunction]
#[pyo3(name = "_session_context_closed", signature = (value))]
fn _session_context_closed(value: Option<String>) -> PyResult<bool> {
    _session_context_closed_inner(value).map_err(error)
}

fn _terminal_session_error_inner(
    status: f64,
    error_marker: Option<String>,
) -> Result<String, String> {
    let out = port::_terminal_session_error(status, error_marker)?;
    Ok(out)
}

/// `_terminal_session_error`.
#[pyfunction]
#[pyo3(name = "_terminal_session_error", signature = (status, error_marker))]
fn _terminal_session_error(status: f64, error_marker: Option<String>) -> PyResult<String> {
    _terminal_session_error_inner(status, error_marker).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "browser_flow_dom")?;
    sub.add_function(wrap_pyfunction!(_is_openai_auth_url, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_unexpected_identity_provider, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_session_context_closed, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_terminal_session_error, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
