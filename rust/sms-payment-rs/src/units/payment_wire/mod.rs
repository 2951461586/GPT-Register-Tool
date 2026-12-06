//! PyO3 bindings for `payment-wire-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;
use pyo3::types::{PyFloat, PyInt};

use crate::pyerr::error;

pub mod port;

fn extract_limit(obj: &Bound<'_, PyAny>) -> Result<port::LimitNum, String> {
    if obj.is_instance_of::<PyFloat>() {
        return obj
            .extract::<f64>()
            .map(port::LimitNum::Float)
            .map_err(|e| format!("TypeError: {e}"));
    }
    if obj.is_instance_of::<PyInt>() {
        return obj
            .extract::<i64>()
            .map(port::LimitNum::Int)
            .map_err(|_| "OverflowError: int too large for the port".to_string());
    }
    let name = obj
        .get_type()
        .name()
        .map(|n| n.to_string())
        .unwrap_or_default();
    Err(format!("TypeError: unsupported argument type {name}"))
}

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
    let limit = match &limit {
        None => None,
        Some(v) => Some(extract_limit(v)?),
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
