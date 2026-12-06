//! PyO3 bindings for `registration-quality-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

pub mod port;

/// `_aggregate_progress_jsonl`.
#[pyfunction]
#[pyo3(name = "_aggregate_progress_jsonl", signature = (raw_jsonl))]
fn _aggregate_progress_jsonl(py: Python<'_>, raw_jsonl: String) -> PyResult<String> {
    let out = py.detach(move || port::_aggregate_progress_jsonl(raw_jsonl));
    Ok(out)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "registration_quality")?;
    sub.add_function(wrap_pyfunction!(_aggregate_progress_jsonl, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
