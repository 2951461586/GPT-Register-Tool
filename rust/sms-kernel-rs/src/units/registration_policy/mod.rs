//! PyO3 bindings for `registration-policy-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn retry_decision_fields_inner(
    value: Bound<'_, PyAny>,
    failure_class: Option<String>,
) -> Result<(String, bool, bool, String, bool, String), String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    port::retry_decision_tuple(value, failure_class)
}

/// `retry_decision_fields`.
#[pyfunction]
#[pyo3(name = "retry_decision_fields", signature = (value, failure_class = None))]
fn retry_decision_fields(
    value: Bound<'_, PyAny>,
    failure_class: Option<String>,
) -> PyResult<(String, bool, bool, String, bool, String)> {
    retry_decision_fields_inner(value, failure_class).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "registration_policy")?;
    sub.add_function(wrap_pyfunction!(retry_decision_fields, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
