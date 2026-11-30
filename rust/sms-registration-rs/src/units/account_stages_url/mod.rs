//! PyO3 bindings for `account-stages-url-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _strip_prompt_query_inner(url: String) -> Result<String, String> {
    let out = port::_strip_prompt_query(url)?;
    Ok(out)
}

/// `_strip_prompt_query`.
#[pyfunction]
#[pyo3(name = "_strip_prompt_query", signature = (url))]
fn _strip_prompt_query(url: String) -> PyResult<String> {
    _strip_prompt_query_inner(url).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_stages_url")?;
    sub.add_function(wrap_pyfunction!(_strip_prompt_query, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
