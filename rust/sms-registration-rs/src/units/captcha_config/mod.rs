//! PyO3 bindings for `captcha-config-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn extract_captcha_config_inner(html: String) -> Result<serde_json::Value, String> {
    let out = port::extract_captcha_config(html)?;
    Ok(out)
}

/// `extract_captcha_config`.
#[pyfunction]
#[pyo3(name = "extract_captcha_config", signature = (html))]
fn extract_captcha_config(py: Python<'_>, html: String) -> PyResult<Py<PyAny>> {
    extract_captcha_config_inner(html)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn _playwright_proxy_inner(
    proxy_url: Bound<'_, PyAny>,
) -> Result<Option<serde_json::Value>, String> {
    let proxy_url: serde_json::Value = crate::pyconv::FromPy::from_py(&proxy_url)?;
    let out = port::_playwright_proxy(proxy_url)?;
    Ok(out)
}

/// `_playwright_proxy`.
#[pyfunction]
#[pyo3(name = "_playwright_proxy", signature = (proxy_url))]
fn _playwright_proxy(py: Python<'_>, proxy_url: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    _playwright_proxy_inner(proxy_url)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn _build_hcaptcha_bridge_html_inner(
    frame_id: String,
    wrapper_url: String,
    site_key: String,
    rqdata: String,
    merchant_id: String,
    locale: String,
) -> Result<String, String> {
    let out = port::_build_hcaptcha_bridge_html(
        frame_id,
        wrapper_url,
        site_key,
        rqdata,
        merchant_id,
        locale,
    )?;
    Ok(out)
}

/// `_build_hcaptcha_bridge_html`.
#[pyfunction]
#[pyo3(name = "_build_hcaptcha_bridge_html", signature = (frame_id, wrapper_url, site_key, rqdata, merchant_id, locale))]
fn _build_hcaptcha_bridge_html(
    frame_id: String,
    wrapper_url: String,
    site_key: String,
    rqdata: String,
    merchant_id: String,
    locale: String,
) -> PyResult<String> {
    _build_hcaptcha_bridge_html_inner(frame_id, wrapper_url, site_key, rqdata, merchant_id, locale)
        .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "captcha_config")?;
    sub.add_function(wrap_pyfunction!(extract_captcha_config, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_playwright_proxy, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_build_hcaptcha_bridge_html, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
