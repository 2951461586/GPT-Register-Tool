//! PyO3 bindings for `http-utils-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _is_allowed_callback_url_inner(
    url: Bound<'_, PyAny>,
    auth_base: Bound<'_, PyAny>,
    chat_base: Bound<'_, PyAny>,
) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let auth_base: serde_json::Value = crate::pyconv::FromPy::from_py(&auth_base)?;
    let chat_base: serde_json::Value = crate::pyconv::FromPy::from_py(&chat_base)?;
    let out = port::_is_allowed_callback_url(url, auth_base, chat_base)?;
    Ok(out)
}

/// `_is_allowed_callback_url`.
#[pyfunction]
#[pyo3(name = "_is_allowed_callback_url", signature = (url, auth_base, chat_base))]
fn _is_allowed_callback_url(
    url: Bound<'_, PyAny>,
    auth_base: Bound<'_, PyAny>,
    chat_base: Bound<'_, PyAny>,
) -> PyResult<bool> {
    _is_allowed_callback_url_inner(url, auth_base, chat_base).map_err(error)
}

fn _minimal_chatgpt_cookie_header_inner(cookie_header: Bound<'_, PyAny>) -> Result<String, String> {
    let cookie_header: serde_json::Value = crate::pyconv::FromPy::from_py(&cookie_header)?;
    let out = port::_minimal_chatgpt_cookie_header(cookie_header)?;
    Ok(out)
}

/// `_minimal_chatgpt_cookie_header`.
#[pyfunction]
#[pyo3(name = "_minimal_chatgpt_cookie_header", signature = (cookie_header))]
fn _minimal_chatgpt_cookie_header(cookie_header: Bound<'_, PyAny>) -> PyResult<String> {
    _minimal_chatgpt_cookie_header_inner(cookie_header).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "http_utils")?;
    sub.add_function(wrap_pyfunction!(_is_allowed_callback_url, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_minimal_chatgpt_cookie_header, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
