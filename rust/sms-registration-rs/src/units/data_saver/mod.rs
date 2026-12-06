//! PyO3 bindings for `data-saver-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn is_cacheable_static_asset_inner(
    url: Bound<'_, PyAny>,
    resource_type: Option<Bound<'_, PyAny>>,
    method: Option<Bound<'_, PyAny>>,
) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let resource_type: Option<serde_json::Value> = match &resource_type {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    let method: Option<serde_json::Value> = match &method {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    let out = port::is_cacheable_static_asset(url, resource_type, method)?;
    Ok(out)
}

/// `is_cacheable_static_asset`.
#[pyfunction]
#[pyo3(name = "is_cacheable_static_asset", signature = (url, resource_type=None, *, method=None))]
fn is_cacheable_static_asset(
    url: Bound<'_, PyAny>,
    resource_type: Option<Bound<'_, PyAny>>,
    method: Option<Bound<'_, PyAny>>,
) -> PyResult<bool> {
    is_cacheable_static_asset_inner(url, resource_type, method).map_err(error)
}

/// `should_abort_request`.
#[pyfunction]
#[pyo3(
    name = "should_abort_request",
    signature = (url, resource_type, enabled, blocked_types, blocked_patterns)
)]
fn should_abort_request(
    url: &str,
    resource_type: &str,
    enabled: bool,
    blocked_types: Vec<String>,
    blocked_patterns: Vec<String>,
) -> PyResult<(bool, String)> {
    Ok(port::should_abort_request_parts(
        url,
        resource_type,
        enabled,
        &blocked_types,
        &blocked_patterns,
    ))
}

/// `classify_request`.
#[pyfunction]
#[pyo3(
    name = "classify_request",
    signature = (url, resource_type, method, enabled, blocked_types, blocked_patterns, cache_enabled)
)]
fn classify_request(
    url: &str,
    resource_type: &str,
    method: &str,
    enabled: bool,
    blocked_types: Vec<String>,
    blocked_patterns: Vec<String>,
    cache_enabled: bool,
) -> PyResult<(bool, String, bool)> {
    port::classify_request_parts(
        url,
        resource_type,
        method,
        enabled,
        &blocked_types,
        &blocked_patterns,
        cache_enabled,
    )
    .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "data_saver")?;
    sub.add_function(wrap_pyfunction!(is_cacheable_static_asset, &sub)?)?;
    sub.add_function(wrap_pyfunction!(should_abort_request, &sub)?)?;
    sub.add_function(wrap_pyfunction!(classify_request, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
