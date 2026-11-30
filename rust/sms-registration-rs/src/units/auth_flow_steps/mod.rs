//! PyO3 bindings for `auth-flow-steps-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _is_chatgpt_auth_login_landing_inner(url: Bound<'_, PyAny>) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let out = port::_is_chatgpt_auth_login_landing(url)?;
    Ok(out)
}

/// `_is_chatgpt_auth_login_landing`.
#[pyfunction]
#[pyo3(name = "_is_chatgpt_auth_login_landing", signature = (url))]
fn _is_chatgpt_auth_login_landing(url: Bound<'_, PyAny>) -> PyResult<bool> {
    _is_chatgpt_auth_login_landing_inner(url).map_err(error)
}

fn _is_signup_password_page_inner(url: Bound<'_, PyAny>) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let out = port::_is_signup_password_page(url)?;
    Ok(out)
}

/// `_is_signup_password_page`.
#[pyfunction]
#[pyo3(name = "_is_signup_password_page", signature = (url))]
fn _is_signup_password_page(url: Bound<'_, PyAny>) -> PyResult<bool> {
    _is_signup_password_page_inner(url).map_err(error)
}

fn _is_signup_password_step_inner(url: Bound<'_, PyAny>) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let out = port::_is_signup_password_step(url)?;
    Ok(out)
}

/// `_is_signup_password_step`.
#[pyfunction]
#[pyo3(name = "_is_signup_password_step", signature = (url))]
fn _is_signup_password_step(url: Bound<'_, PyAny>) -> PyResult<bool> {
    _is_signup_password_step_inner(url).map_err(error)
}

fn _is_email_verification_step_inner(url: Bound<'_, PyAny>) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let out = port::_is_email_verification_step(url)?;
    Ok(out)
}

/// `_is_email_verification_step`.
#[pyfunction]
#[pyo3(name = "_is_email_verification_step", signature = (url))]
fn _is_email_verification_step(url: Bound<'_, PyAny>) -> PyResult<bool> {
    _is_email_verification_step_inner(url).map_err(error)
}

fn so_token_flow_inner(token: Bound<'_, PyAny>) -> Result<String, String> {
    let token: serde_json::Value = crate::pyconv::FromPy::from_py(&token)?;
    let out = port::so_token_flow(token)?;
    Ok(out)
}

/// `so_token_flow`.
#[pyfunction]
#[pyo3(name = "so_token_flow", signature = (token))]
fn so_token_flow(token: Bound<'_, PyAny>) -> PyResult<String> {
    so_token_flow_inner(token).map_err(error)
}

fn same_flow_so_token_inner(
    token: Bound<'_, PyAny>,
    expected_flow: Bound<'_, PyAny>,
) -> Result<serde_json::Value, String> {
    let token: serde_json::Value = crate::pyconv::FromPy::from_py(&token)?;
    let expected_flow: serde_json::Value = crate::pyconv::FromPy::from_py(&expected_flow)?;
    let out = port::same_flow_so_token(token, expected_flow)?;
    Ok(out)
}

/// `same_flow_so_token`.
#[pyfunction]
#[pyo3(name = "same_flow_so_token", signature = (token, expected_flow))]
fn same_flow_so_token(
    py: Python<'_>,
    token: Bound<'_, PyAny>,
    expected_flow: Bound<'_, PyAny>,
) -> PyResult<Py<PyAny>> {
    same_flow_so_token_inner(token, expected_flow)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "auth_flow_steps")?;
    sub.add_function(wrap_pyfunction!(_is_chatgpt_auth_login_landing, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_is_signup_password_page, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_is_signup_password_step, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_is_email_verification_step, &sub)?)?;
    sub.add_function(wrap_pyfunction!(so_token_flow, &sub)?)?;
    sub.add_function(wrap_pyfunction!(same_flow_so_token, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
