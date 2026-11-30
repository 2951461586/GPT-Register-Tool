//! PyO3 bindings for `payment-wire-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn extract_web_deployment_attestation_inner(html: Bound<'_, PyAny>) -> Result<String, String> {
    let html: serde_json::Value = crate::pyconv::FromPy::from_py(&html)?;
    let out = port::extract_web_deployment_attestation(html)?;
    Ok(out)
}

/// `extract_web_deployment_attestation`.
#[pyfunction]
#[pyo3(name = "extract_web_deployment_attestation", signature = (html))]
fn extract_web_deployment_attestation(html: Bound<'_, PyAny>) -> PyResult<String> {
    extract_web_deployment_attestation_inner(html).map_err(error)
}

fn _compact_diagnostic_inner(
    value: Bound<'_, PyAny>,
    limit: Option<Bound<'_, PyAny>>,
) -> Result<String, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let limit: Option<Num> = match &limit {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    let out = port::_compact_diagnostic(value, limit)?;
    Ok(out)
}

/// `_compact_diagnostic`.
#[pyfunction]
#[pyo3(name = "_compact_diagnostic", signature = (value, limit=None))]
fn _compact_diagnostic(
    value: Bound<'_, PyAny>,
    limit: Option<Bound<'_, PyAny>>,
) -> PyResult<String> {
    _compact_diagnostic_inner(value, limit).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "payment_wire")?;
    sub.add_function(wrap_pyfunction!(extract_web_deployment_attestation, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_compact_diagnostic, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
