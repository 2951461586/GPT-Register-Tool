//! PyO3 bindings for `sentinel-client-digest-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _secret_digest_inner(value: Option<String>) -> Result<String, String> {
    let out = port::_secret_digest(value)?;
    Ok(out)
}

/// `_secret_digest`.
#[pyfunction]
#[pyo3(name = "_secret_digest", signature = (value))]
fn _secret_digest(value: Option<String>) -> PyResult<String> {
    _secret_digest_inner(value).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "sentinel_client_digest")?;
    sub.add_function(wrap_pyfunction!(_secret_digest, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
