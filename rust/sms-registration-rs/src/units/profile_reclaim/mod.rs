//! PyO3 bindings for `profile-reclaim-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _references_profile_inner(command_line: String, target: String) -> Result<bool, String> {
    let out = port::_references_profile(command_line, target)?;
    Ok(out)
}

/// `_references_profile`.
#[pyfunction]
#[pyo3(name = "_references_profile", signature = (command_line, target))]
fn _references_profile(command_line: String, target: String) -> PyResult<bool> {
    _references_profile_inner(command_line, target).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "profile_reclaim")?;
    sub.add_function(wrap_pyfunction!(_references_profile, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
