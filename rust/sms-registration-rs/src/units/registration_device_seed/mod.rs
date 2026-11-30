//! PyO3 bindings for `registration-device-seed-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _derive_seeded_device_ids_inner(key: String) -> Result<(String, String), String> {
    let out = port::_derive_seeded_device_ids(key);
    Ok(out)
}

/// `_derive_seeded_device_ids`.
#[pyfunction]
#[pyo3(name = "_derive_seeded_device_ids", signature = (key))]
fn _derive_seeded_device_ids(py: Python<'_>, key: String) -> PyResult<Py<PyAny>> {
    _derive_seeded_device_ids_inner(key)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "registration_device_seed")?;
    sub.add_function(wrap_pyfunction!(_derive_seeded_device_ids, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
