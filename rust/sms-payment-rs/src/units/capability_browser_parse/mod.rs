//! PyO3 bindings for `capability-browser-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _playwright_proxy_inner(proxy: Bound<'_, PyAny>) -> Result<Option<serde_json::Value>, String> {
    let proxy: serde_json::Value = crate::pyconv::FromPy::from_py(&proxy)?;
    let out = port::_playwright_proxy(proxy)?;
    Ok(out)
}

/// `_playwright_proxy`.
#[pyfunction]
#[pyo3(name = "_playwright_proxy", signature = (proxy))]
fn _playwright_proxy(py: Python<'_>, proxy: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    _playwright_proxy_inner(proxy)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "capability_browser_parse")?;
    sub.add_function(wrap_pyfunction!(_playwright_proxy, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
