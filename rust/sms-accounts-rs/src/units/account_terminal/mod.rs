//! PyO3 bindings for `account-terminal-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn text_has_account_deactivated_inner(text: Option<String>) -> Result<bool, String> {
    let out = port::text_has_account_deactivated(text)?;
    Ok(out)
}

/// `text_has_account_deactivated`.
#[pyfunction]
#[pyo3(name = "text_has_account_deactivated", signature = (text))]
fn text_has_account_deactivated(text: Option<String>) -> PyResult<bool> {
    text_has_account_deactivated_inner(text).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_terminal")?;
    sub.add_function(wrap_pyfunction!(text_has_account_deactivated, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
