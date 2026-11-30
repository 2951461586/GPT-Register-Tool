//! PyO3 bindings for `auth-wire-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _is_existing_login_redirect_inner(url: Bound<'_, PyAny>) -> Result<bool, String> {
    let url: serde_json::Value = crate::pyconv::FromPy::from_py(&url)?;
    let out = port::_is_existing_login_redirect(url)?;
    Ok(out)
}

/// `_is_existing_login_redirect`.
#[pyfunction]
#[pyo3(name = "_is_existing_login_redirect", signature = (url))]
fn _is_existing_login_redirect(url: Bound<'_, PyAny>) -> PyResult<bool> {
    _is_existing_login_redirect_inner(url).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "auth_wire")?;
    sub.add_function(wrap_pyfunction!(_is_existing_login_redirect, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
