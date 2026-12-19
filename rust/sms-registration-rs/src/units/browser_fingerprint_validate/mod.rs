//! PyO3 bindings for `browser-fingerprint-validate-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

/// `validate_browser_profile`.
#[pyfunction]
#[pyo3(name = "validate_browser_profile", signature = (profile))]
fn validate_browser_profile(py: Python<'_>, profile: Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let profile = crate::pyconv::FromPy::from_py(&profile).map_err(error)?;
    py.detach(move || port::validate_browser_profile(&profile))
        .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "browser_fingerprint_validate")?;
    sub.add_function(wrap_pyfunction!(validate_browser_profile, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
