//! PyO3 bindings for `env-loader-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _parse_lines_inner(lines: Vec<String>) -> Result<serde_json::Value, String> {
    let out = port::_parse_lines(lines)?;
    Ok(out)
}

/// `_parse_lines`.
#[pyfunction]
#[pyo3(name = "_parse_lines", signature = (lines))]
fn _parse_lines(py: Python<'_>, lines: Vec<String>) -> PyResult<Py<PyAny>> {
    _parse_lines_inner(lines)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "env_loader")?;
    sub.add_function(wrap_pyfunction!(_parse_lines, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
