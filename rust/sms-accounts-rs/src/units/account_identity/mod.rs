//! PyO3 bindings for `account-identity-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn proxy_egress_key_inner(proxy: Bound<'_, PyAny>) -> Result<String, String> {
    let proxy: serde_json::Value = crate::pyconv::FromPy::from_py(&proxy)?;
    let out = port::proxy_egress_key(proxy)?;
    Ok(out)
}

/// `proxy_egress_key`.
#[pyfunction]
#[pyo3(name = "proxy_egress_key", signature = (proxy))]
fn proxy_egress_key(proxy: Bound<'_, PyAny>) -> PyResult<String> {
    proxy_egress_key_inner(proxy).map_err(error)
}

fn chatgpt_account_id_from_token_inner(value: String) -> Result<String, String> {
    let out = port::chatgpt_account_id_from_token(value)?;
    Ok(out)
}

/// `chatgpt_account_id_from_token`.
#[pyfunction]
#[pyo3(name = "chatgpt_account_id_from_token", signature = (value))]
fn chatgpt_account_id_from_token(value: String) -> PyResult<String> {
    chatgpt_account_id_from_token_inner(value).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_identity")?;
    sub.add_function(wrap_pyfunction!(proxy_egress_key, &sub)?)?;
    sub.add_function(wrap_pyfunction!(chatgpt_account_id_from_token, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
