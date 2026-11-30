//! PyO3 bindings for `qualification-batch-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _proxy_fingerprint_inner(proxy: Bound<'_, PyAny>) -> Result<serde_json::Value, String> {
    let proxy: serde_json::Value = crate::pyconv::FromPy::from_py(&proxy)?;
    let out = port::_proxy_fingerprint(proxy)?;
    Ok(out)
}

/// `_proxy_fingerprint`.
#[pyfunction]
#[pyo3(name = "_proxy_fingerprint", signature = (proxy))]
fn _proxy_fingerprint(py: Python<'_>, proxy: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    _proxy_fingerprint_inner(proxy)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn _stripe_reason_text_inner(text: Bound<'_, PyAny>) -> Result<String, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::_stripe_reason_text(text)?;
    Ok(out)
}

/// `_stripe_reason_text`.
#[pyfunction]
#[pyo3(name = "_stripe_reason_text", signature = (text))]
fn _stripe_reason_text(text: Bound<'_, PyAny>) -> PyResult<String> {
    _stripe_reason_text_inner(text).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "qualification_batch_parse")?;
    sub.add_function(wrap_pyfunction!(_proxy_fingerprint, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_stripe_reason_text, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
