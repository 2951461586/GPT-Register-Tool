//! PyO3 bindings for `protocol-payment-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

fn encode_rv_timestamp_inner(
    rv_ts: Bound<'_, PyAny>,
    rv: Bound<'_, PyAny>,
    sv: Bound<'_, PyAny>,
) -> Result<String, String> {
    let rv_ts: serde_json::Value = crate::pyconv::FromPy::from_py(&rv_ts)?;
    let rv: serde_json::Value = crate::pyconv::FromPy::from_py(&rv)?;
    let sv: serde_json::Value = crate::pyconv::FromPy::from_py(&sv)?;
    let out = port::encode_rv_timestamp(rv_ts, rv, sv)?;
    Ok(out)
}

/// `encode_rv_timestamp`.
#[pyfunction]
#[pyo3(name = "encode_rv_timestamp", signature = (rv_ts, rv, sv))]
fn encode_rv_timestamp(
    rv_ts: Bound<'_, PyAny>,
    rv: Bound<'_, PyAny>,
    sv: Bound<'_, PyAny>,
) -> PyResult<String> {
    encode_rv_timestamp_inner(rv_ts, rv, sv).map_err(error)
}

fn _decode_rv_timestamp_dict_inner(
    value: Bound<'_, PyAny>,
) -> Result<Option<serde_json::Value>, String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value)?;
    let out = port::_decode_rv_timestamp_dict(value)?;
    Ok(out)
}

/// `_decode_rv_timestamp_dict`.
#[pyfunction]
#[pyo3(name = "_decode_rv_timestamp_dict", signature = (value))]
fn _decode_rv_timestamp_dict(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    _decode_rv_timestamp_dict_inner(value)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn _extract_rv_build_fields_dict_inner(
    text: Bound<'_, PyAny>,
) -> Result<Option<serde_json::Value>, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::_extract_rv_build_fields_dict(text)?;
    Ok(out)
}

/// `_extract_rv_build_fields_dict`.
#[pyfunction]
#[pyo3(name = "_extract_rv_build_fields_dict", signature = (text))]
fn _extract_rv_build_fields_dict(py: Python<'_>, text: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    _extract_rv_build_fields_dict_inner(text)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn rv_timestamp_from_script_inner(text: Bound<'_, PyAny>) -> Result<Option<String>, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::rv_timestamp_from_script(text)?;
    Ok(out)
}

/// `rv_timestamp_from_script`.
#[pyfunction]
#[pyo3(name = "rv_timestamp_from_script", signature = (text))]
fn rv_timestamp_from_script(text: Bound<'_, PyAny>) -> PyResult<Option<String>> {
    rv_timestamp_from_script_inner(text).map_err(error)
}

fn _quote_from_payload_str_inner(
    payload: Bound<'_, PyAny>,
    default_currency: Option<Bound<'_, PyAny>>,
) -> Result<(Option<String>, String), String> {
    let payload: serde_json::Value = crate::pyconv::FromPy::from_py(&payload)?;
    let default_currency: Option<serde_json::Value> = match &default_currency {
        None => None,
        Some(v) => Some(crate::pyconv::FromPy::from_py(v)?),
    };
    let out = port::_quote_from_payload_str(payload, default_currency)?;
    Ok(out)
}

/// `_quote_from_payload_str`.
#[pyfunction]
#[pyo3(name = "_quote_from_payload_str", signature = (payload, default_currency=None))]
fn _quote_from_payload_str(
    py: Python<'_>,
    payload: Bound<'_, PyAny>,
    default_currency: Option<Bound<'_, PyAny>>,
) -> PyResult<Py<PyAny>> {
    _quote_from_payload_str_inner(payload, default_currency)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn value_or_json_str(py: Python<'_>, obj: &Bound<'_, PyAny>) -> Result<serde_json::Value, String> {
    if let Ok(raw_json) = obj.extract::<String>() {
        Ok(py
            .detach(|| serde_json::from_str::<serde_json::Value>(&raw_json))
            .unwrap_or(serde_json::Value::Null))
    } else {
        crate::pyconv::FromPy::from_py(obj)
    }
}

#[pyfunction]
#[pyo3(name = "normalize_card", signature = (card))]
fn normalize_card(py: Python<'_>, card: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let val = crate::pyconv::FromPy::from_py(&card).unwrap_or(serde_json::Value::Null);
    let out = port::normalize_card(val).map_err(error)?;
    crate::pyconv::to_py(py, &out)
}

#[pyfunction]
#[pyo3(name = "payment_intent_from_confirm", signature = (payload))]
fn payment_intent_from_confirm(
    py: Python<'_>,
    payload: Bound<'_, PyAny>,
) -> PyResult<(String, String, String)> {
    let val = value_or_json_str(py, &payload).map_err(error)?;
    port::payment_intent_from_confirm(val).map_err(error)
}

#[pyfunction]
#[pyo3(name = "project_elements_context", signature = (payload))]
fn project_elements_context(py: Python<'_>, payload: Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let val = value_or_json_str(py, &payload).unwrap_or(serde_json::Value::Null);
    let out = port::project_elements_context(val).map_err(error)?;
    crate::pyconv::to_py(py, &out)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "protocol_payment")?;
    sub.add_function(wrap_pyfunction!(encode_rv_timestamp, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_decode_rv_timestamp_dict, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_extract_rv_build_fields_dict, &sub)?)?;
    sub.add_function(wrap_pyfunction!(rv_timestamp_from_script, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_quote_from_payload_str, &sub)?)?;
    sub.add_function(wrap_pyfunction!(normalize_card, &sub)?)?;
    sub.add_function(wrap_pyfunction!(payment_intent_from_confirm, &sub)?)?;
    sub.add_function(wrap_pyfunction!(project_elements_context, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
