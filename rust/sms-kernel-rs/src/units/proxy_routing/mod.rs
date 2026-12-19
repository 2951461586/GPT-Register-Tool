//! PyO3 bindings for `proxy-routing-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn value_arg(value: &Bound<'_, PyAny>) -> Result<serde_json::Value, String> {
    crate::pyconv::FromPy::from_py(value)
}

/// `parse_lane_proxy_pool`.
#[pyfunction]
#[pyo3(name = "parse_lane_proxy_pool", signature = (value))]
fn parse_lane_proxy_pool(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let value = value_arg(&value).map_err(error)?;
    py.detach(move || port::parse_lane_proxy_pool(&value))
        .map_err(error)
}

/// `canonical_lane_pool`.
#[pyfunction]
#[pyo3(name = "canonical_lane_pool", signature = (config, lane))]
fn canonical_lane_pool(
    py: Python<'_>,
    config: Bound<'_, PyAny>,
    lane: String,
) -> PyResult<Option<Vec<String>>> {
    let config = value_arg(&config).map_err(error)?;
    py.detach(move || port::canonical_lane_pool(&config, &lane))
        .map_err(error)
}

/// `canonical_payment_pools`.
#[pyfunction]
#[pyo3(name = "canonical_payment_pools", signature = (config))]
fn canonical_payment_pools(py: Python<'_>, config: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let config = value_arg(&config).map_err(error)?;
    let out = py
        .detach(move || port::canonical_payment_pools(&config))
        .map_err(error)?;
    match out {
        Some(value) => crate::pyconv::to_py(py, &value),
        None => Ok(py.None()),
    }
}

/// `proxy_pool_for`.
#[pyfunction]
#[pyo3(name = "proxy_pool_for", signature = (config, lane))]
fn proxy_pool_for(py: Python<'_>, config: Bound<'_, PyAny>, lane: String) -> PyResult<Vec<String>> {
    let config = value_arg(&config).map_err(error)?;
    py.detach(move || port::proxy_pool_for(&config, &lane))
        .map_err(error)
}

/// `proxy_affinity`.
#[pyfunction]
#[pyo3(name = "proxy_affinity", signature = (proxy, pool_index))]
fn proxy_affinity(py: Python<'_>, proxy: Option<String>, pool_index: i64) -> PyResult<Py<PyAny>> {
    let out = py
        .detach(move || port::proxy_affinity(proxy, pool_index))
        .map_err(error)?;
    crate::pyconv::to_py(py, &out)
}

/// `_endpoint_matches`.
#[pyfunction]
#[pyo3(name = "_endpoint_matches", signature = (proxy, affinity))]
fn _endpoint_matches(py: Python<'_>, proxy: String, affinity: Bound<'_, PyAny>) -> PyResult<bool> {
    let affinity = value_arg(&affinity).map_err(error)?;
    py.detach(move || port::endpoint_matches(&proxy, &affinity))
        .map_err(error)
}

/// `legacy_mailbox_proxy_candidates`.
#[pyfunction]
#[pyo3(name = "legacy_mailbox_proxy_candidates", signature = (config, operation_proxy = None))]
fn legacy_mailbox_proxy_candidates(
    py: Python<'_>,
    config: Bound<'_, PyAny>,
    operation_proxy: Option<String>,
) -> PyResult<Vec<String>> {
    let config = value_arg(&config).map_err(error)?;
    Ok(py
        .detach(move || port::legacy_mailbox_proxy_candidates(&config, operation_proxy.as_deref())))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "proxy_routing")?;
    sub.add_function(wrap_pyfunction!(parse_lane_proxy_pool, &sub)?)?;
    sub.add_function(wrap_pyfunction!(canonical_lane_pool, &sub)?)?;
    sub.add_function(wrap_pyfunction!(canonical_payment_pools, &sub)?)?;
    sub.add_function(wrap_pyfunction!(proxy_pool_for, &sub)?)?;
    sub.add_function(wrap_pyfunction!(proxy_affinity, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_endpoint_matches, &sub)?)?;
    sub.add_function(wrap_pyfunction!(legacy_mailbox_proxy_candidates, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
