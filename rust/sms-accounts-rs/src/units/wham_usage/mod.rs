//! PyO3 bindings for `wham-usage-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn parse_wham_usage_inner(body: Bound<'_, PyAny>) -> Result<Option<serde_json::Value>, String> {
    let body: serde_json::Value = crate::pyconv::FromPy::from_py(&body)?;
    let out = port::parse_wham_usage(body)?;
    Ok(out)
}

/// `parse_wham_usage`.
#[pyfunction]
#[pyo3(name = "parse_wham_usage", signature = (body))]
fn parse_wham_usage(py: Python<'_>, body: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    parse_wham_usage_inner(body)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "wham_usage")?;
    sub.add_function(wrap_pyfunction!(parse_wham_usage, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
