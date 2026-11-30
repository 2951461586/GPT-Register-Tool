//! PyO3 bindings for `liveness-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _is_token_invalid_inner(status_code: f64, error_text: String) -> Result<bool, String> {
    let out = port::_is_token_invalid(status_code, error_text)?;
    Ok(out)
}

/// `_is_token_invalid`.
#[pyfunction]
#[pyo3(name = "_is_token_invalid", signature = (status_code, error_text))]
fn _is_token_invalid(status_code: f64, error_text: String) -> PyResult<bool> {
    _is_token_invalid_inner(status_code, error_text).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "liveness_parse")?;
    sub.add_function(wrap_pyfunction!(_is_token_invalid, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
