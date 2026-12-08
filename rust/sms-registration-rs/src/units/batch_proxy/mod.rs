//! PyO3 bindings for `batch-proxy-rs`.

#![allow(clippy::too_many_arguments)]

use std::collections::HashMap;

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn _interleave_proxy_endpoints_inner(proxies: Vec<String>) -> Result<Vec<String>, String> {
    port::_interleave_proxy_endpoints(proxies)
}

/// `_interleave_proxy_endpoints`.
#[pyfunction]
#[pyo3(name = "_interleave_proxy_endpoints", signature = (proxies))]
fn _interleave_proxy_endpoints(proxies: Vec<String>) -> PyResult<Vec<String>> {
    _interleave_proxy_endpoints_inner(proxies).map_err(error)
}

/// `_interleave_by_exit_ip`.
#[pyfunction]
#[pyo3(name = "_interleave_by_exit_ip", signature = (proxies, exit_ips))]
fn _interleave_by_exit_ip(
    py: Python<'_>,
    proxies: Vec<String>,
    exit_ips: HashMap<String, String>,
) -> Vec<String> {
    py.detach(move || port::interleave_by_exit_ip_vec(proxies, &exit_ips))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "batch_proxy")?;
    sub.add_function(wrap_pyfunction!(_interleave_proxy_endpoints, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_interleave_by_exit_ip, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
