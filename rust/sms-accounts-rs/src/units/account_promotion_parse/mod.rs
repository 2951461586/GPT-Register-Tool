//! PyO3 bindings for `account-promotion-parse-rs`.

#![allow(clippy::too_many_arguments)]
#![forbid(unsafe_code)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

#[pyfunction]
#[pyo3(
    name = "_extract_personal_account_id",
    signature = (accounts, fallback_account_id = None)
)]
fn extract_personal_account_id(
    accounts: Bound<'_, PyAny>,
    fallback_account_id: Option<String>,
) -> PyResult<String> {
    let val = crate::pyconv::from_py(&accounts).map_err(error)?;
    port::extract_personal_account_id(val, fallback_account_id).map_err(error)
}

#[pyfunction]
#[pyo3(
    name = "parse_accounts_check",
    signature = (body, account_id = None, *, raw_json = false)
)]
fn parse_accounts_check(
    py: Python<'_>,
    body: Bound<'_, PyAny>,
    account_id: Option<String>,
    raw_json: bool,
) -> PyResult<Py<PyAny>> {
    let val = if raw_json {
        let text = body.extract::<String>()?;
        py.detach(|| serde_json::from_str::<serde_json::Value>(&text))
            .map_err(|_| pyo3::exceptions::PyValueError::new_err("invalid_json"))?
    } else {
        crate::pyconv::from_py(&body).map_err(error)?
    };
    let out = port::parse_accounts_check(val, account_id).map_err(error)?;
    crate::pyconv::to_py(py, &out)
}

#[pyfunction]
#[pyo3(name = "parse_coupon_check", signature = (body, *, raw_json = false))]
fn parse_coupon_check(
    py: Python<'_>,
    body: Bound<'_, PyAny>,
    raw_json: bool,
) -> PyResult<Py<PyAny>> {
    let val = if raw_json {
        let text = body.extract::<String>()?;
        let parsed = py
            .detach(|| serde_json::from_str::<serde_json::Value>(&text))
            .map_err(|_| pyo3::exceptions::PyValueError::new_err("invalid_json"))?;
        if !parsed.is_object() {
            return Err(pyo3::exceptions::PyTypeError::new_err(
                "coupon_body_not_dict",
            ));
        }
        parsed
    } else {
        crate::pyconv::from_py(&body).map_err(error)?
    };
    let out = port::parse_coupon_check(val).map_err(error)?;
    crate::pyconv::to_py(py, &out)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "account_promotion_parse")?;
    sub.add_function(wrap_pyfunction!(extract_personal_account_id, &sub)?)?;
    sub.add_function(wrap_pyfunction!(parse_accounts_check, &sub)?)?;
    sub.add_function(wrap_pyfunction!(parse_coupon_check, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
