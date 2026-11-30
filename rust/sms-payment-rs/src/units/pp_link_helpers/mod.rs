//! PyO3 bindings for `pp-link-helpers-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn normalize_proxy_template_inner(template: Bound<'_, PyAny>) -> Result<String, String> {
    let template: serde_json::Value = crate::pyconv::FromPy::from_py(&template)?;
    let out = port::normalize_proxy_template(template)?;
    Ok(out)
}

/// `normalize_proxy_template`.
#[pyfunction]
#[pyo3(name = "normalize_proxy_template", signature = (template))]
fn normalize_proxy_template(template: Bound<'_, PyAny>) -> PyResult<String> {
    normalize_proxy_template_inner(template).map_err(error)
}

fn proxy_for_country_template_inner(
    template: Bound<'_, PyAny>,
    country: Bound<'_, PyAny>,
) -> Result<String, String> {
    let template: serde_json::Value = crate::pyconv::FromPy::from_py(&template)?;
    let country: serde_json::Value = crate::pyconv::FromPy::from_py(&country)?;
    let out = port::proxy_for_country_template(template, country)?;
    Ok(out)
}

/// `proxy_for_country_template`.
#[pyfunction]
#[pyo3(name = "proxy_for_country_template", signature = (template, country))]
fn proxy_for_country_template(
    template: Bound<'_, PyAny>,
    country: Bound<'_, PyAny>,
) -> PyResult<String> {
    proxy_for_country_template_inner(template, country).map_err(error)
}

fn is_paypal_ba_approve_url_inner(url: Bound<'_, PyAny>) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let out = port::is_paypal_ba_approve_url(url)?;
    Ok(out)
}

/// `is_paypal_ba_approve_url`.
#[pyfunction]
#[pyo3(name = "is_paypal_ba_approve_url", signature = (url))]
fn is_paypal_ba_approve_url(url: Bound<'_, PyAny>) -> PyResult<bool> {
    is_paypal_ba_approve_url_inner(url).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "pp_link_helpers")?;
    sub.add_function(wrap_pyfunction!(normalize_proxy_template, &sub)?)?;
    sub.add_function(wrap_pyfunction!(proxy_for_country_template, &sub)?)?;
    sub.add_function(wrap_pyfunction!(is_paypal_ba_approve_url, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
