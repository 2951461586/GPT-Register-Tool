//! PyO3 bindings for `codex-jwt-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _jwt_claims_inner(token: String) -> Result<serde_json::Value, String> {
    let out = port::_jwt_claims(token)?;
    Ok(out)
}

/// `_jwt_claims`.
#[pyfunction]
#[pyo3(name = "_jwt_claims", signature = (token))]
fn _jwt_claims(py: Python<'_>, token: String) -> PyResult<Py<PyAny>> {
    _jwt_claims_inner(token)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "codex_jwt")?;
    sub.add_function(wrap_pyfunction!(_jwt_claims, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
