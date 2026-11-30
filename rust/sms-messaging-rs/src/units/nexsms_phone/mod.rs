//! PyO3 bindings for `nexsms-phone-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn api_phone_number_inner(phone: String) -> Result<String, String> {
    let out = port::api_phone_number(phone)?;
    Ok(out)
}

/// `api_phone_number`.
#[pyfunction]
#[pyo3(name = "api_phone_number", signature = (phone))]
fn api_phone_number(phone: String) -> PyResult<String> {
    api_phone_number_inner(phone).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "nexsms_phone")?;
    sub.add_function(wrap_pyfunction!(api_phone_number, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
