//! PyO3 bindings for `account-lifecycle-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _email_core_inner(email: String) -> Result<String, String> {
    let out = port::_email_core(email)?;
    Ok(out)
}

/// `_email_core`.
#[pyfunction]
#[pyo3(name = "_email_core", signature = (email))]
fn _email_core(email: String) -> PyResult<String> {
    _email_core_inner(email).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_lifecycle")?;
    sub.add_function(wrap_pyfunction!(_email_core, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
