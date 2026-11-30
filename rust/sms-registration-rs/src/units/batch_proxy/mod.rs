//! PyO3 bindings for `batch-proxy-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _interleave_proxy_endpoints_inner(proxies: Vec<String>) -> Result<Vec<String>, String> {
    let out = port::_interleave_proxy_endpoints(proxies)?;
    Ok(out)
}

/// `_interleave_proxy_endpoints`.
#[pyfunction]
#[pyo3(name = "_interleave_proxy_endpoints", signature = (proxies))]
fn _interleave_proxy_endpoints(proxies: Vec<String>) -> PyResult<Vec<String>> {
    _interleave_proxy_endpoints_inner(proxies).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "batch_proxy")?;
    sub.add_function(wrap_pyfunction!(_interleave_proxy_endpoints, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
