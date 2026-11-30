//! PyO3 bindings for `token-telemetry-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _parse_token_claims_and_hash_inner(token: Option<String>) -> Result<(String, i64, i64), String> {
    let out = port::_parse_token_claims_and_hash(token)?;
    Ok(out)
}

/// `_parse_token_claims_and_hash`.
#[pyfunction]
#[pyo3(name = "_parse_token_claims_and_hash", signature = (token))]
fn _parse_token_claims_and_hash(py: Python<'_>, token: Option<String>) -> PyResult<Py<PyAny>> {
    _parse_token_claims_and_hash_inner(token)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "token_telemetry")?;
    sub.add_function(wrap_pyfunction!(_parse_token_claims_and_hash, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
