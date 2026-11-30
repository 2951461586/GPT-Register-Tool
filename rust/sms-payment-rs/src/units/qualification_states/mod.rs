//! PyO3 bindings for `qualification-states-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn qualification_state_inner(result: Bound<'_, PyAny>) -> Result<String, String> {
    let result: serde_json::Value = crate::pyconv::FromPy::from_py(&result)?;
    let out = port::qualification_state(result)?;
    Ok(out)
}

/// `qualification_state`.
#[pyfunction]
#[pyo3(name = "qualification_state", signature = (result))]
fn qualification_state(result: Bound<'_, PyAny>) -> PyResult<String> {
    qualification_state_inner(result).map_err(error)
}

fn qualification_label_inner(
    result: Bound<'_, PyAny>,
    method: Option<Bound<'_, PyAny>>,
) -> Result<String, String> {
    let result: serde_json::Value = crate::pyconv::FromPy::from_py(&result)?;
    let method: Option<serde_json::Value> = match &method {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    let out = port::qualification_label(result, method)?;
    Ok(out)
}

/// `qualification_label`.
#[pyfunction]
#[pyo3(name = "qualification_label", signature = (result, method=None))]
fn qualification_label(
    result: Bound<'_, PyAny>,
    method: Option<Bound<'_, PyAny>>,
) -> PyResult<String> {
    qualification_label_inner(result, method).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "qualification_states")?;
    sub.add_function(wrap_pyfunction!(qualification_state, &sub)?)?;
    sub.add_function(wrap_pyfunction!(qualification_label, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
