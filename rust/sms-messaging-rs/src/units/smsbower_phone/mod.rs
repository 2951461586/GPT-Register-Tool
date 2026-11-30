//! PyO3 bindings for `smsbower-phone-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn normalize_phone_inner(phone: String) -> Result<String, String> {
    let out = port::normalize_phone(phone)?;
    Ok(out)
}

/// `normalize_phone`.
#[pyfunction]
#[pyo3(name = "normalize_phone", signature = (phone))]
fn normalize_phone(phone: String) -> PyResult<String> {
    normalize_phone_inner(phone).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "smsbower_phone")?;
    sub.add_function(wrap_pyfunction!(normalize_phone, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
