//! PyO3 bindings for `agent-identity-jwt-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _jwt_claims_inner(access_token: String) -> Result<serde_json::Value, String> {
    let out = port::_jwt_claims(access_token)?;
    Ok(out)
}

/// `_jwt_claims`.
#[pyfunction]
#[pyo3(name = "_jwt_claims", signature = (access_token))]
fn _jwt_claims(py: Python<'_>, access_token: String) -> PyResult<Py<PyAny>> {
    _jwt_claims_inner(access_token)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn _chatgpt_user_id_inner(access_token: String) -> Result<String, String> {
    let out = port::_chatgpt_user_id(access_token)?;
    Ok(out)
}

/// `_chatgpt_user_id`.
#[pyfunction]
#[pyo3(name = "_chatgpt_user_id", signature = (access_token))]
fn _chatgpt_user_id(access_token: String) -> PyResult<String> {
    _chatgpt_user_id_inner(access_token).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "agent_identity_jwt")?;
    sub.add_function(wrap_pyfunction!(_jwt_claims, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_chatgpt_user_id, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
