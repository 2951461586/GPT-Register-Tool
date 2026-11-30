//! PyO3 bindings for `session-refresh-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _has_session_cookie_inner(cookie_header: Option<String>) -> Result<bool, String> {
    let out = port::_has_session_cookie(cookie_header)?;
    Ok(out)
}

/// `_has_session_cookie`.
#[pyfunction]
#[pyo3(name = "_has_session_cookie", signature = (cookie_header))]
fn _has_session_cookie(cookie_header: Option<String>) -> PyResult<bool> {
    _has_session_cookie_inner(cookie_header).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "session_refresh_parse")?;
    sub.add_function(wrap_pyfunction!(_has_session_cookie, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
