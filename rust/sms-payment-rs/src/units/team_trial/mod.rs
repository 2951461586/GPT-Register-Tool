//! PyO3 bindings for `team-trial-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _jwt_chatgpt_account_id_inner(access_token: String) -> Result<String, String> {
    let out = port::_jwt_chatgpt_account_id(access_token)?;
    Ok(out)
}

/// `_jwt_chatgpt_account_id`.
#[pyfunction]
#[pyo3(name = "_jwt_chatgpt_account_id", signature = (access_token))]
fn _jwt_chatgpt_account_id(access_token: String) -> PyResult<String> {
    _jwt_chatgpt_account_id_inner(access_token).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "team_trial")?;
    sub.add_function(wrap_pyfunction!(_jwt_chatgpt_account_id, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
