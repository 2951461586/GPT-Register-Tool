//! PyO3 bindings for `sms-code-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _extract_sms_code_inner(text: Bound<'_, PyAny>) -> Result<Option<String>, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::_extract_sms_code(text)?;
    Ok(out)
}

/// `_extract_sms_code`.
#[pyfunction]
#[pyo3(name = "_extract_sms_code", signature = (text))]
fn _extract_sms_code(text: Bound<'_, PyAny>) -> PyResult<Option<String>> {
    _extract_sms_code_inner(text).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "sms_code")?;
    sub.add_function(wrap_pyfunction!(_extract_sms_code, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
