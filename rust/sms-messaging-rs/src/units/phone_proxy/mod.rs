//! PyO3 bindings for `phone-proxy-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;
#[allow(unused_imports)]
use crate::pynum::Num;

pub mod port;

fn _api_url_for_region_inner(api_url: String, country_iso: String) -> Result<String, String> {
    let out = port::_api_url_for_region(api_url, country_iso)?;
    Ok(out)
}

/// `_api_url_for_region`.
#[pyfunction]
#[pyo3(name = "_api_url_for_region", signature = (api_url, country_iso))]
fn _api_url_for_region(api_url: String, country_iso: String) -> PyResult<String> {
    _api_url_for_region_inner(api_url, country_iso).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "phone_proxy")?;
    sub.add_function(wrap_pyfunction!(_api_url_for_region, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
