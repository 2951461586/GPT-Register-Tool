//! PyO3 bindings for `proxy-bridge-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _addr_type_inner(host: String) -> Result<i64, String> {
    let out = port::_addr_type(host)?;
    Ok(out)
}

/// `_addr_type`.
#[pyfunction]
#[pyo3(name = "_addr_type", signature = (host))]
fn _addr_type(host: String) -> PyResult<i64> {
    _addr_type_inner(host).map_err(error)
}

fn _host_matches_blocked_inner(host: Option<String>, rules: Vec<String>) -> Result<bool, String> {
    let out = port::_host_matches_blocked(host, rules)?;
    Ok(out)
}

/// `_host_matches_blocked`.
#[pyfunction]
#[pyo3(name = "_host_matches_blocked", signature = (host, rules))]
fn _host_matches_blocked(host: Option<String>, rules: Vec<String>) -> PyResult<bool> {
    _host_matches_blocked_inner(host, rules).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "proxy_bridge_parse")?;
    sub.add_function(wrap_pyfunction!(_addr_type, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_host_matches_blocked, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
