//! PyO3 bindings for `stage-proxy-key-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn proxy_key_inner(proxy: Option<String>) -> Result<String, String> {
    let out = port::proxy_key(proxy)?;
    Ok(out)
}

/// `proxy_key`.
#[pyfunction]
#[pyo3(name = "proxy_key", signature = (proxy))]
fn proxy_key(proxy: Option<String>) -> PyResult<String> {
    proxy_key_inner(proxy).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "stage_proxy_key")?;
    sub.add_function(wrap_pyfunction!(proxy_key, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
