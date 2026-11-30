//! PyO3 bindings for `registration-quality-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _aggregate_progress_jsonl_inner(raw_jsonl: String) -> Result<String, String> {
    let out = port::_aggregate_progress_jsonl(raw_jsonl);
    Ok(out)
}

/// `_aggregate_progress_jsonl`.
#[pyfunction]
#[pyo3(name = "_aggregate_progress_jsonl", signature = (raw_jsonl))]
fn _aggregate_progress_jsonl(raw_jsonl: String) -> PyResult<String> {
    _aggregate_progress_jsonl_inner(raw_jsonl).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "registration_quality")?;
    sub.add_function(wrap_pyfunction!(_aggregate_progress_jsonl, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
