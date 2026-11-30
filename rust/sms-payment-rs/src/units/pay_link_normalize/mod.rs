//! PyO3 bindings for `pay-link-normalize-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _normalized_contract_value_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_normalized_contract_value(value)?;
    Ok(out)
}

/// `_normalized_contract_value`.
#[pyfunction]
#[pyo3(name = "_normalized_contract_value", signature = (value))]
fn _normalized_contract_value(value: Bound<'_, PyAny>) -> PyResult<String> {
    _normalized_contract_value_inner(value).map_err(error)
}

fn _canonical_terminal_state_inner(value: Bound<'_, PyAny>) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_canonical_terminal_state(value)?;
    Ok(out)
}

/// `_canonical_terminal_state`.
#[pyfunction]
#[pyo3(name = "_canonical_terminal_state", signature = (value))]
fn _canonical_terminal_state(value: Bound<'_, PyAny>) -> PyResult<String> {
    _canonical_terminal_state_inner(value).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "pay_link_normalize")?;
    sub.add_function(wrap_pyfunction!(_normalized_contract_value, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_canonical_terminal_state, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
