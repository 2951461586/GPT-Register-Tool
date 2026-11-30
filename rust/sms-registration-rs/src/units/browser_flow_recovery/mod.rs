//! PyO3 bindings for `browser-flow-recovery-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn is_navigation_retryable_inner(err: Option<String>) -> Result<bool, String> {
    let out = port::is_navigation_retryable(err)?;
    Ok(out)
}

/// `is_navigation_retryable`.
#[pyfunction]
#[pyo3(name = "is_navigation_retryable", signature = (err))]
fn is_navigation_retryable(err: Option<String>) -> PyResult<bool> {
    is_navigation_retryable_inner(err).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "browser_flow_recovery")?;
    sub.add_function(wrap_pyfunction!(is_navigation_retryable, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
