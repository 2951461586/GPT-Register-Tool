//! PyO3 bindings for `cpa-classify-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn classify_cpa_auth_file_inner(item: Bound<'_, PyAny>) -> Result<String, String> {
    let item: serde_json::Value = crate::pyconv::FromPy::from_py(&item)?;
    let out = port::classify_cpa_auth_file(item)?;
    Ok(out)
}

/// `classify_cpa_auth_file`.
#[pyfunction]
#[pyo3(name = "classify_cpa_auth_file", signature = (item))]
fn classify_cpa_auth_file(item: Bound<'_, PyAny>) -> PyResult<String> {
    classify_cpa_auth_file_inner(item).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "cpa_classify")?;
    sub.add_function(wrap_pyfunction!(classify_cpa_auth_file, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
