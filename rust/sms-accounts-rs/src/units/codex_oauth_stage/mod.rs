//! PyO3 bindings for `codex-oauth-stage-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _detect_protocol_stage_inner(url: Option<String>) -> Result<String, String> {
    let out = port::_detect_protocol_stage(url)?;
    Ok(out)
}

/// `_detect_protocol_stage`.
#[pyfunction]
#[pyo3(name = "_detect_protocol_stage", signature = (url))]
fn _detect_protocol_stage(url: Option<String>) -> PyResult<String> {
    _detect_protocol_stage_inner(url).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "codex_oauth_stage")?;
    sub.add_function(wrap_pyfunction!(_detect_protocol_stage, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
