//! PyO3 bindings for `paypal-proxy-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn is_retryable_network_error_inner(err_text: Option<String>) -> Result<bool, String> {
    let out = port::is_retryable_network_error(err_text)?;
    Ok(out)
}

/// `is_retryable_network_error`.
#[pyfunction]
#[pyo3(name = "is_retryable_network_error", signature = (err_text))]
fn is_retryable_network_error(err_text: Option<String>) -> PyResult<bool> {
    is_retryable_network_error_inner(err_text).map_err(error)
}

fn _proxy_scheme_candidates_inner(proxy: Option<String>) -> Result<Vec<String>, String> {
    let out = port::_proxy_scheme_candidates(proxy)?;
    Ok(out)
}

/// `_proxy_scheme_candidates`.
#[pyfunction]
#[pyo3(name = "_proxy_scheme_candidates", signature = (proxy))]
fn _proxy_scheme_candidates(proxy: Option<String>) -> PyResult<Vec<String>> {
    _proxy_scheme_candidates_inner(proxy).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "paypal_proxy_parse")?;
    sub.add_function(wrap_pyfunction!(is_retryable_network_error, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_proxy_scheme_candidates, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
