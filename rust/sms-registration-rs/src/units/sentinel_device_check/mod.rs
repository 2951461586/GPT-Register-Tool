//! PyO3 bindings for `sentinel-device-check-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _validate_sentinel_device_payload_inner(
    expected: String,
    actual: String,
    sentinel_token: String,
    sentinel_oauth_token: String,
    cookie_header: String,
) -> Result<String, String> {
    let out = port::_validate_sentinel_device_payload(
        expected,
        actual,
        sentinel_token,
        sentinel_oauth_token,
        cookie_header,
    );
    Ok(out)
}

/// `_validate_sentinel_device_payload`.
#[pyfunction]
#[pyo3(name = "_validate_sentinel_device_payload", signature = (expected, actual, sentinel_token, sentinel_oauth_token, cookie_header))]
fn _validate_sentinel_device_payload(
    expected: String,
    actual: String,
    sentinel_token: String,
    sentinel_oauth_token: String,
    cookie_header: String,
) -> PyResult<String> {
    _validate_sentinel_device_payload_inner(
        expected,
        actual,
        sentinel_token,
        sentinel_oauth_token,
        cookie_header,
    )
    .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "sentinel_device_check")?;
    sub.add_function(wrap_pyfunction!(_validate_sentinel_device_payload, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
