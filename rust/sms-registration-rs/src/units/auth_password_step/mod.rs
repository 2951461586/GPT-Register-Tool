//! PyO3 bindings for `auth-password-step-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _is_login_password_step_inner(
    url: Option<String>,
    payload: Option<Bound<'_, PyAny>>,
) -> Result<bool, String> {
    let payload: Option<serde_json::Value> = match &payload {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    let out = port::_is_login_password_step(url, payload)?;
    Ok(out)
}

/// `_is_login_password_step`.
#[pyfunction]
#[pyo3(name = "_is_login_password_step", signature = (url, payload=None))]
fn _is_login_password_step(
    url: Option<String>,
    payload: Option<Bound<'_, PyAny>>,
) -> PyResult<bool> {
    _is_login_password_step_inner(url, payload).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "auth_password_step")?;
    sub.add_function(wrap_pyfunction!(_is_login_password_step, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
