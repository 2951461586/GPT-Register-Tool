//! PyO3 bindings for `browser-flow-decisions-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn needs_chat_base_navigation_inner(
    chat_base: Option<String>,
    page_url: Option<String>,
) -> Result<bool, String> {
    let out = port::needs_chat_base_navigation(chat_base, page_url)?;
    Ok(out)
}

/// `needs_chat_base_navigation`.
#[pyfunction]
#[pyo3(name = "needs_chat_base_navigation", signature = (chat_base, page_url))]
fn needs_chat_base_navigation(
    chat_base: Option<String>,
    page_url: Option<String>,
) -> PyResult<bool> {
    needs_chat_base_navigation_inner(chat_base, page_url).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "browser_flow_decisions")?;
    sub.add_function(wrap_pyfunction!(needs_chat_base_navigation, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
