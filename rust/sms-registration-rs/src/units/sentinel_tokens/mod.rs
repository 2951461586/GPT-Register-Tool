//! PyO3 bindings for `sentinel-tokens-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _solve_pow_inner(seed: String, difficulty_hex: String) -> Result<String, String> {
    let out = port::_solve_pow(seed, difficulty_hex)?;
    Ok(out)
}

/// `_solve_pow`.
#[pyfunction]
#[pyo3(name = "_solve_pow", signature = (seed, difficulty_hex))]
fn _solve_pow(seed: String, difficulty_hex: String) -> PyResult<String> {
    _solve_pow_inner(seed, difficulty_hex).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "sentinel_tokens")?;
    sub.add_function(wrap_pyfunction!(_solve_pow, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
