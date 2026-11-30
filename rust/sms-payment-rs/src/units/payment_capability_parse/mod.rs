//! PyO3 bindings for `payment-capability-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _redact_capability_error_inner(text: Option<String>) -> Result<String, String> {
    let out = port::_redact_capability_error(text)?;
    Ok(out)
}

/// `_redact_capability_error`.
#[pyfunction]
#[pyo3(name = "_redact_capability_error", signature = (text))]
fn _redact_capability_error(text: Option<String>) -> PyResult<String> {
    _redact_capability_error_inner(text).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "payment_capability_parse")?;
    sub.add_function(wrap_pyfunction!(_redact_capability_error, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
