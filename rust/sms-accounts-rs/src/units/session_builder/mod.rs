//! PyO3 bindings for `session-builder-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _session_token_from_cookie_header_inner(cookie_header: String) -> Result<String, String> {
    let out = port::_session_token_from_cookie_header(cookie_header)?;
    Ok(out)
}

/// `_session_token_from_cookie_header`.
#[pyfunction]
#[pyo3(name = "_session_token_from_cookie_header", signature = (cookie_header))]
fn _session_token_from_cookie_header(cookie_header: String) -> PyResult<String> {
    _session_token_from_cookie_header_inner(cookie_header).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "session_builder")?;
    sub.add_function(wrap_pyfunction!(_session_token_from_cookie_header, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
