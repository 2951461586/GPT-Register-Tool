//! PyO3 bindings for `paypal-config-picker-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _safe_paypal_session_stem_inner(email: Option<String>) -> Result<String, String> {
    let out = port::_safe_paypal_session_stem(email)?;
    Ok(out)
}

/// `_safe_paypal_session_stem`.
#[pyfunction]
#[pyo3(name = "_safe_paypal_session_stem", signature = (email))]
fn _safe_paypal_session_stem(email: Option<String>) -> PyResult<String> {
    _safe_paypal_session_stem_inner(email).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "paypal_config_picker")?;
    sub.add_function(wrap_pyfunction!(_safe_paypal_session_stem, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
