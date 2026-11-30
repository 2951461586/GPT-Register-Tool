//! PyO3 bindings for `sub2api-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _normalize_sub2api_origin_inner(api_url: String) -> Result<String, String> {
    let out = port::_normalize_sub2api_origin(api_url)?;
    Ok(out)
}

/// `_normalize_sub2api_origin`.
#[pyfunction]
#[pyo3(name = "_normalize_sub2api_origin", signature = (api_url))]
fn _normalize_sub2api_origin(api_url: String) -> PyResult<String> {
    _normalize_sub2api_origin_inner(api_url).map_err(error)
}

fn _parse_int_list_inner(value: Bound<'_, PyAny>) -> Result<Vec<i64>, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_parse_int_list(value)?;
    Ok(out)
}

/// `_parse_int_list`.
#[pyfunction]
#[pyo3(name = "_parse_int_list", signature = (value))]
fn _parse_int_list(value: Bound<'_, PyAny>) -> PyResult<Vec<i64>> {
    _parse_int_list_inner(value).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "sub2api_parse")?;
    sub.add_function(wrap_pyfunction!(_normalize_sub2api_origin, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_int_list, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
