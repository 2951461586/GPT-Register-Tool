//! PyO3 bindings for `paypal-dom-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _value_matches_inner(actual: String, expected: String) -> Result<bool, String> {
    let out = port::_value_matches(actual, expected)?;
    Ok(out)
}

/// `_value_matches`.
#[pyfunction]
#[pyo3(name = "_value_matches", signature = (actual, expected))]
fn _value_matches(actual: String, expected: String) -> PyResult<bool> {
    _value_matches_inner(actual, expected).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "paypal_dom")?;
    sub.add_function(wrap_pyfunction!(_value_matches, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
