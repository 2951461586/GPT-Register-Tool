//! PyO3 bindings for `geo-payload-parse-rs`.

#![allow(clippy::too_many_arguments)]
#![forbid(unsafe_code)]

use pyo3::prelude::*;
use pyo3::types::PyTuple;

use crate::pyerr::error;

pub mod port;

#[pyfunction]
#[pyo3(name = "_extract_asn", signature = (data))]
fn extract_asn(data: Bound<'_, PyAny>) -> PyResult<String> {
    let val = crate::pyconv::from_py(&data).map_err(error)?;
    port::extract_asn(val).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_parse_trace_fields", signature = (text))]
fn parse_trace_fields(text: Option<String>) -> PyResult<Option<(String, String)>> {
    port::parse_trace_fields(text).map_err(error)
}

#[pyfunction]
#[pyo3(name = "_normalize_geo_fields", signature = (data))]
fn normalize_geo_fields(py: Python<'_>, data: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let val = if let Ok(raw_json) = data.extract::<String>() {
        let Ok(parsed) = serde_json::from_str::<serde_json::Value>(&raw_json) else {
            return Ok(py.None());
        };
        parsed
    } else {
        let Ok(converted) = crate::pyconv::from_py(&data) else {
            return Ok(py.None());
        };
        converted
    };
    let Some(f) = port::normalize_geo_fields(val).map_err(error)? else {
        return Ok(py.None());
    };
    let items: [Py<PyAny>; 13] = [
        f.ip.into_pyobject(py)?.into_any().unbind(),
        f.country.into_pyobject(py)?.into_any().unbind(),
        f.rejected_country.into_pyobject(py)?.into_any().unbind(),
        f.region.into_pyobject(py)?.into_any().unbind(),
        f.city.into_pyobject(py)?.into_any().unbind(),
        f.timezone.into_pyobject(py)?.into_any().unbind(),
        f.org.into_pyobject(py)?.into_any().unbind(),
        f.asn.into_pyobject(py)?.into_any().unbind(),
        f.isp.into_pyobject(py)?.into_any().unbind(),
        f.reverse_dns.into_pyobject(py)?.into_any().unbind(),
        f.is_proxy.into_pyobject(py)?.to_owned().into_any().unbind(),
        f.is_vpn.into_pyobject(py)?.to_owned().into_any().unbind(),
        f.is_hosting
            .into_pyobject(py)?
            .to_owned()
            .into_any()
            .unbind(),
    ];
    Ok(PyTuple::new(py, items)?.into_any().unbind())
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "geo_payload_parse")?;
    sub.add_function(wrap_pyfunction!(extract_asn, &sub)?)?;
    sub.add_function(wrap_pyfunction!(parse_trace_fields, &sub)?)?;
    sub.add_function(wrap_pyfunction!(normalize_geo_fields, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
