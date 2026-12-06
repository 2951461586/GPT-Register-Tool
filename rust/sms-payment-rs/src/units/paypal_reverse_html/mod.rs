//! PyO3 bindings for `paypal-reverse-html-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn extract_hidden_fields_inner(form_html: String) -> Result<serde_json::Value, String> {
    let out = port::extract_hidden_fields(form_html)?;
    Ok(out)
}

/// `extract_hidden_fields`.
#[pyfunction]
#[pyo3(name = "extract_hidden_fields", signature = (form_html))]
fn extract_hidden_fields(py: Python<'_>, form_html: String) -> PyResult<Py<PyAny>> {
    extract_hidden_fields_inner(form_html)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn extract_input_fields_inner(form_html: String) -> Result<serde_json::Value, String> {
    let out = port::extract_input_fields(form_html)?;
    Ok(out)
}

/// `extract_input_fields`.
#[pyfunction]
#[pyo3(name = "extract_input_fields", signature = (form_html))]
fn extract_input_fields(py: Python<'_>, form_html: String) -> PyResult<Py<PyAny>> {
    extract_input_fields_inner(form_html)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn extract_select_fields_inner(form_html: String) -> Result<serde_json::Value, String> {
    let out = port::extract_select_fields(form_html)?;
    Ok(out)
}

/// `extract_select_fields`.
#[pyfunction]
#[pyo3(name = "extract_select_fields", signature = (form_html))]
fn extract_select_fields(py: Python<'_>, form_html: String) -> PyResult<Py<PyAny>> {
    extract_select_fields_inner(form_html)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn find_signup_form_inner(
    html: String,
    current_url: String,
) -> Result<Option<(String, serde_json::Value)>, String> {
    let out = port::find_signup_form(html, current_url)?;
    Ok(out)
}

/// `find_signup_form`.
#[pyfunction]
#[pyo3(name = "find_signup_form", signature = (html, current_url))]
fn find_signup_form(py: Python<'_>, html: String, current_url: String) -> PyResult<Py<PyAny>> {
    find_signup_form_inner(html, current_url)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn find_submit_form_inner(
    html: String,
    current_url: String,
) -> Result<Option<(String, serde_json::Value)>, String> {
    let out = port::find_submit_form(html, current_url)?;
    Ok(out)
}

/// `find_submit_form`.
#[pyfunction]
#[pyo3(name = "find_submit_form", signature = (html, current_url))]
fn find_submit_form(py: Python<'_>, html: String, current_url: String) -> PyResult<Py<PyAny>> {
    find_submit_form_inner(html, current_url)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn extract_challenge_form_inner(
    html: String,
    current_url: String,
) -> Result<Option<(String, serde_json::Value)>, String> {
    let out = port::extract_challenge_form(html, current_url)?;
    Ok(out)
}

/// `extract_challenge_form`.
#[pyfunction]
#[pyo3(name = "extract_challenge_form", signature = (html, current_url))]
fn extract_challenge_form(
    py: Python<'_>,
    html: String,
    current_url: String,
) -> PyResult<Py<PyAny>> {
    extract_challenge_form_inner(html, current_url)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

/// `find_form_by_fields`.
#[pyfunction]
#[pyo3(name = "find_form_by_fields", signature = (html, current_url, field_names))]
fn find_form_by_fields(
    py: Python<'_>,
    html: String,
    current_url: String,
    field_names: Vec<String>,
) -> PyResult<Py<PyAny>> {
    py.detach(|| port::find_form_by_fields(html, current_url, field_names))
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "paypal_reverse_html")?;
    sub.add_function(wrap_pyfunction!(extract_hidden_fields, &sub)?)?;
    sub.add_function(wrap_pyfunction!(extract_input_fields, &sub)?)?;
    sub.add_function(wrap_pyfunction!(extract_select_fields, &sub)?)?;
    sub.add_function(wrap_pyfunction!(find_form_by_fields, &sub)?)?;
    sub.add_function(wrap_pyfunction!(find_signup_form, &sub)?)?;
    sub.add_function(wrap_pyfunction!(find_submit_form, &sub)?)?;
    sub.add_function(wrap_pyfunction!(extract_challenge_form, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
