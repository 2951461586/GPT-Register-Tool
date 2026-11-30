//! PyO3 bindings for `store-normalize-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _normalize_account_email_inner(email: Bound<'_, PyAny>) -> Result<String, String> {
    let email: serde_json::Value = crate::pyconv::FromPy::from_py(&email)?;
    let out = port::_normalize_account_email(email)?;
    Ok(out)
}

/// `_normalize_account_email`.
#[pyfunction]
#[pyo3(name = "_normalize_account_email", signature = (email))]
fn _normalize_account_email(email: Bound<'_, PyAny>) -> PyResult<String> {
    _normalize_account_email_inner(email).map_err(error)
}

fn _looks_codex_refresh_token_inner(token: Bound<'_, PyAny>) -> Result<bool, String> {
    let token: serde_json::Value = crate::pyconv::FromPy::from_py(&token)?;
    let out = port::_looks_codex_refresh_token(token)?;
    Ok(out)
}

/// `_looks_codex_refresh_token`.
#[pyfunction]
#[pyo3(name = "_looks_codex_refresh_token", signature = (token))]
fn _looks_codex_refresh_token(token: Bound<'_, PyAny>) -> PyResult<bool> {
    _looks_codex_refresh_token_inner(token).map_err(error)
}

fn _jwt_account_type_inner(access_token: Bound<'_, PyAny>) -> Result<String, String> {
    let access_token: serde_json::Value = crate::pyconv::FromPy::from_py(&access_token)?;
    let out = port::_jwt_account_type(access_token)?;
    Ok(out)
}

/// `_jwt_account_type`.
#[pyfunction]
#[pyo3(name = "_jwt_account_type", signature = (access_token))]
fn _jwt_account_type(access_token: Bound<'_, PyAny>) -> PyResult<String> {
    _jwt_account_type_inner(access_token).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "store_normalize")?;
    sub.add_function(wrap_pyfunction!(_normalize_account_email, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_looks_codex_refresh_token, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_jwt_account_type, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
