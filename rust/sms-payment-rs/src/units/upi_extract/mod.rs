//! PyO3 bindings for `upi-extract-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

/// `_upi_scrape_page_identity`.
#[pyfunction]
#[pyo3(name = "_upi_scrape_page_identity", signature = (html))]
fn _upi_scrape_page_identity(
    py: Python<'_>,
    html: Bound<'_, PyAny>,
) -> PyResult<(String, String, String)> {
    let html: serde_json::Value = crate::pyconv::FromPy::from_py(&html).map_err(error)?;
    py.detach(move || port::upi_scrape_page_identity(&html))
        .map_err(error)
}

/// `_upi_collect_urls`.
#[pyfunction]
#[pyo3(name = "_upi_collect_urls", signature = (payload))]
fn _upi_collect_urls(py: Python<'_>, payload: Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let payload: serde_json::Value = crate::pyconv::FromPy::from_py(&payload).map_err(error)?;
    py.detach(move || port::upi_collect_urls(payload))
        .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "upi_extract")?;
    sub.add_function(wrap_pyfunction!(_upi_scrape_page_identity, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_upi_collect_urls, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
