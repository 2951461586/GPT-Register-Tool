//! PyO3 bindings for `browser-flow-session-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _browser_failure_class_inner(code: Option<String>) -> Result<String, String> {
    let out = port::_browser_failure_class(code)?;
    Ok(out)
}

/// `_browser_failure_class`.
#[pyfunction]
#[pyo3(name = "_browser_failure_class", signature = (code))]
fn _browser_failure_class(code: Option<String>) -> PyResult<String> {
    _browser_failure_class_inner(code).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "browser_flow_session")?;
    sub.add_function(wrap_pyfunction!(_browser_failure_class, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
