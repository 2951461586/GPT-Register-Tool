//! PyO3 bindings for `account-scan-jwt-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _jwt_plan_type_inner(token: String) -> Result<serde_json::Value, String> {
    let out = port::_jwt_plan_type(token)?;
    Ok(out)
}

/// `_jwt_plan_type`.
#[pyfunction]
#[pyo3(name = "_jwt_plan_type", signature = (token))]
fn _jwt_plan_type(py: Python<'_>, token: String) -> PyResult<Py<PyAny>> {
    _jwt_plan_type_inner(token)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_scan_jwt")?;
    sub.add_function(wrap_pyfunction!(_jwt_plan_type, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
