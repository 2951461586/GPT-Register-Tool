//! PyO3 bindings for `operation-journal-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _hash_public_operation_id_inner(raw: Option<String>) -> Result<String, String> {
    let out = port::_hash_public_operation_id(raw)?;
    Ok(out)
}

/// `_hash_public_operation_id`.
#[pyfunction]
#[pyo3(name = "_hash_public_operation_id", signature = (raw))]
fn _hash_public_operation_id(raw: Option<String>) -> PyResult<String> {
    _hash_public_operation_id_inner(raw).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "operation_journal")?;
    sub.add_function(wrap_pyfunction!(_hash_public_operation_id, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
