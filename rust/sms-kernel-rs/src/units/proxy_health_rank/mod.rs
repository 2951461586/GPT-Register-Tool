//! PyO3 bindings for `proxy-health-rank-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

/// `proxy_health_key`.
#[pyfunction]
#[pyo3(name = "proxy_health_key", signature = (proxy))]
fn proxy_health_key(proxy: String) -> String {
    port::proxy_health_key(proxy)
}

/// `proxy_health_template_key`.
#[pyfunction]
#[pyo3(name = "proxy_health_template_key", signature = (proxy))]
fn proxy_health_template_key(py: Python<'_>, proxy: String) -> PyResult<String> {
    py.detach(move || port::proxy_health_template_key(proxy))
        .map_err(error)
}

/// `rank_proxies`.
#[pyfunction]
#[pyo3(name = "rank_proxies", signature = (health_json, proxies, now))]
fn rank_proxies(
    py: Python<'_>,
    health_json: String,
    proxies: Vec<String>,
    now: f64,
) -> PyResult<Vec<String>> {
    py.detach(move || port::rank_proxies(health_json, proxies, now))
        .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "proxy_health_rank")?;
    sub.add_function(wrap_pyfunction!(proxy_health_key, &sub)?)?;
    sub.add_function(wrap_pyfunction!(proxy_health_template_key, &sub)?)?;
    sub.add_function(wrap_pyfunction!(rank_proxies, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
