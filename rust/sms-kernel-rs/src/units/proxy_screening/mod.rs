//! PyO3 bindings for `proxy-screening-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn classify_network_type_inner(intel: Bound<'_, PyAny>) -> Result<String, String> {
    let intel: serde_json::Value = crate::pyconv::FromPy::from_py(&intel)?;
    let out = port::classify_network_type(intel)?;
    Ok(out)
}

/// `classify_network_type`.
#[pyfunction]
#[pyo3(name = "classify_network_type", signature = (intel))]
fn classify_network_type(intel: Bound<'_, PyAny>) -> PyResult<String> {
    classify_network_type_inner(intel).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "proxy_screening")?;
    sub.add_function(wrap_pyfunction!(classify_network_type, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
