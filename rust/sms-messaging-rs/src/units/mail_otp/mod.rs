//! PyO3 bindings for `mail-otp-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _extract_otp_from_text_inner(text: Bound<'_, PyAny>) -> Result<String, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::_extract_otp_from_text(text)?;
    Ok(out)
}

/// `_extract_otp_from_text`.
#[pyfunction]
#[pyo3(name = "_extract_otp_from_text", signature = (text))]
fn _extract_otp_from_text(text: Bound<'_, PyAny>) -> PyResult<String> {
    _extract_otp_from_text_inner(text).map_err(error)
}

fn _looks_fake_otp_context_inner(lowered_text: Bound<'_, PyAny>) -> Result<bool, String> {
    let lowered_text: serde_json::Value = crate::pyconv::FromPy::from_py(&lowered_text)?;
    let out = port::_looks_fake_otp_context(lowered_text)?;
    Ok(out)
}

/// `_looks_fake_otp_context`.
#[pyfunction]
#[pyo3(name = "_looks_fake_otp_context", signature = (lowered_text))]
fn _looks_fake_otp_context(lowered_text: Bound<'_, PyAny>) -> PyResult<bool> {
    _looks_fake_otp_context_inner(lowered_text).map_err(error)
}

fn _message_looks_fake_otp_noise_inner(text: Bound<'_, PyAny>) -> Result<bool, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::_message_looks_fake_otp_noise(text)?;
    Ok(out)
}

/// `_message_looks_fake_otp_noise`.
#[pyfunction]
#[pyo3(name = "_message_looks_fake_otp_noise", signature = (text))]
fn _message_looks_fake_otp_noise(text: Bound<'_, PyAny>) -> PyResult<bool> {
    _message_looks_fake_otp_noise_inner(text).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "mail_otp")?;
    sub.add_function(wrap_pyfunction!(_extract_otp_from_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_looks_fake_otp_context, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_message_looks_fake_otp_noise, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
