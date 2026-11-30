//! PyO3 bindings for `paypal-auth-queue-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _account_ref_inner(email: Option<String>) -> Result<String, String> {
    let out = port::_account_ref(email)?;
    Ok(out)
}

/// `_account_ref`.
#[pyfunction]
#[pyo3(name = "_account_ref", signature = (email))]
fn _account_ref(email: Option<String>) -> PyResult<String> {
    _account_ref_inner(email).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "paypal_auth_queue")?;
    sub.add_function(wrap_pyfunction!(_account_ref, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
