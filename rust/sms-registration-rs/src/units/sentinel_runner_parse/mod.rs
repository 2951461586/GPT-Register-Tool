//! PyO3 bindings for `sentinel-runner-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _impersonate_version_inner(impersonate: Option<String>) -> Result<String, String> {
    let out = port::_impersonate_version(impersonate)?;
    Ok(out)
}

/// `_impersonate_version`.
#[pyfunction]
#[pyo3(name = "_impersonate_version", signature = (impersonate))]
fn _impersonate_version(impersonate: Option<String>) -> PyResult<String> {
    _impersonate_version_inner(impersonate).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "sentinel_runner_parse")?;
    sub.add_function(wrap_pyfunction!(_impersonate_version, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
