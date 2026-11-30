//! PyO3 bindings for `tls-fingerprint-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn permute_extension_order_inner(base: String, seed: String) -> Result<String, String> {
    let out = port::permute_extension_order(base, seed)?;
    Ok(out)
}

/// `permute_extension_order`.
#[pyfunction]
#[pyo3(name = "permute_extension_order", signature = (base, seed))]
fn permute_extension_order(base: String, seed: String) -> PyResult<String> {
    permute_extension_order_inner(base, seed).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "tls_fingerprint")?;
    sub.add_function(wrap_pyfunction!(permute_extension_order, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
