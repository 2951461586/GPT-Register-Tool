//! PyO3 bindings for `cookie-header-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

/// `session_token_from_cookie`.
#[pyfunction]
#[pyo3(name = "session_token_from_cookie", signature = (value))]
fn session_token_from_cookie(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    py.detach(move || port::session_token_from_cookie(value))
        .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "cookie_header")?;
    sub.add_function(wrap_pyfunction!(session_token_from_cookie, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
