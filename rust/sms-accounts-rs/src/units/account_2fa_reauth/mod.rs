//! PyO3 bindings for `account-2fa-reauth-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _needs_reauth_inner(err_text: Option<String>) -> Result<bool, String> {
    let out = port::_needs_reauth(err_text)?;
    Ok(out)
}

/// `_needs_reauth`.
#[pyfunction]
#[pyo3(name = "_needs_reauth", signature = (err_text))]
fn _needs_reauth(err_text: Option<String>) -> PyResult<bool> {
    _needs_reauth_inner(err_text).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_2fa_reauth")?;
    sub.add_function(wrap_pyfunction!(_needs_reauth, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
