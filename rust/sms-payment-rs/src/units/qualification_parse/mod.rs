//! PyO3 bindings for `qualification-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn parse_method_selection_inner(value: String) -> Result<Vec<String>, String> {
    let out = port::parse_method_selection(value)?;
    Ok(out)
}

/// `parse_method_selection`.
#[pyfunction]
#[pyo3(name = "parse_method_selection", signature = (value))]
fn parse_method_selection(value: String) -> PyResult<Vec<String>> {
    parse_method_selection_inner(value).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "qualification_parse")?;
    sub.add_function(wrap_pyfunction!(parse_method_selection, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
