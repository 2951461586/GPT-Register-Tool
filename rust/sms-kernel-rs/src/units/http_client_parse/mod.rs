//! PyO3 bindings for `http-client-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn is_transient_transport_error_inner(err: Option<String>) -> Result<bool, String> {
    let out = port::is_transient_transport_error(err)?;
    Ok(out)
}

/// `is_transient_transport_error`.
#[pyfunction]
#[pyo3(name = "is_transient_transport_error", signature = (err))]
fn is_transient_transport_error(err: Option<String>) -> PyResult<bool> {
    is_transient_transport_error_inner(err).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "http_client_parse")?;
    sub.add_function(wrap_pyfunction!(is_transient_transport_error, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
