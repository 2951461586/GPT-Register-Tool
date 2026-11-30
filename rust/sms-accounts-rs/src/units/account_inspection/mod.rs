//! PyO3 bindings for `account-inspection-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn decode_jwt_exp_inner(token: Bound<'_, PyAny>) -> Result<Option<f64>, String> {
    let token: serde_json::Value = crate::pyconv::FromPy::from_py(&token)?;
    let out = port::decode_jwt_exp(token)?;
    Ok(out)
}

/// `decode_jwt_exp`.
#[pyfunction]
#[pyo3(name = "decode_jwt_exp", signature = (token))]
fn decode_jwt_exp(token: Bound<'_, PyAny>) -> PyResult<Option<f64>> {
    decode_jwt_exp_inner(token).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_inspection")?;
    sub.add_function(wrap_pyfunction!(decode_jwt_exp, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
