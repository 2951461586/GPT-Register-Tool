//! PyO3 bindings for `extract-server-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _validate_api_base_inner(api_base: String) -> Result<bool, String> {
    let out = port::_validate_api_base(api_base)?;
    Ok(out)
}

/// `_validate_api_base`.
#[pyfunction]
#[pyo3(name = "_validate_api_base", signature = (api_base))]
fn _validate_api_base(api_base: String) -> PyResult<bool> {
    _validate_api_base_inner(api_base).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "extract_server_parse")?;
    sub.add_function(wrap_pyfunction!(_validate_api_base, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
