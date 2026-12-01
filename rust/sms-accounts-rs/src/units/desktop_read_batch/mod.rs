//! PyO3 bindings for `desktop-read-batch-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyList, PyString, PyTuple};
use serde_json::Value;

use crate::pyerr::error;

pub mod port;

/// Convert a parsed JSON `Value` straight to a Python object without wire-format markers.
fn json_value_to_py(py: Python<'_>, value: &Value) -> PyResult<Py<PyAny>> {
    Ok(match value {
        Value::Null => py.None(),
        Value::Bool(b) => PyBool::new(py, *b).to_owned().into_any().unbind(),
        Value::Number(n) => {
            if let Some(i) = n.as_i64() {
                i.into_pyobject(py)?.into_any().unbind()
            } else if let Some(u) = n.as_u64() {
                u.into_pyobject(py)?.into_any().unbind()
            } else if let Some(f) = n.as_f64() {
                PyFloat::new(py, f).into_any().unbind()
            } else {
                py.import("builtins")?
                    .getattr("int")?
                    .call1((n.to_string(),))?
                    .unbind()
            }
        }
        Value::String(s) => PyString::new(py, s).into_any().unbind(),
        Value::Array(items) => {
            let mut out = Vec::with_capacity(items.len());
            for item in items {
                out.push(json_value_to_py(py, item)?);
            }
            PyList::new(py, out)?.into_any().unbind()
        }
        Value::Object(map) => {
            let dict = PyDict::new(py);
            for (k, v) in map {
                dict.set_item(k, json_value_to_py(py, v)?)?;
            }
            dict.into_any().unbind()
        }
    })
}

/// `_sanitize_raw_json_batch`.
#[pyfunction]
#[pyo3(name = "_sanitize_raw_json_batch", signature = (raw_jsons))]
fn _sanitize_raw_json_batch(py: Python<'_>, raw_jsons: Vec<String>) -> PyResult<Py<PyAny>> {
    let sanitized = py
        .detach(|| port::_sanitize_raw_json_batch(&raw_jsons))
        .map_err(error)?;
    let mut items = Vec::with_capacity(sanitized.len());
    for value in &sanitized {
        items.push(json_value_to_py(py, value)?);
    }
    Ok(PyList::new(py, items)?.into_any().unbind())
}

/// `_batch_read_session_file_states`.
#[pyfunction]
#[pyo3(name = "_batch_read_session_file_states", signature = (paths))]
fn _batch_read_session_file_states(py: Python<'_>, paths: Vec<String>) -> PyResult<Py<PyAny>> {
    let outcomes = py
        .detach(|| port::_batch_read_session_file_states(&paths))
        .map_err(error)?;
    let mut items = Vec::with_capacity(outcomes.len());
    for outcome in outcomes {
        let obj = match outcome {
            None => py.None(),
            Some(port::SessionFileState {
                has_access_token,
                has_refresh_token,
                account_type,
                at_probe_status_code,
            }) => PyTuple::new(
                py,
                [
                    PyBool::new(py, has_access_token)
                        .to_owned()
                        .into_any()
                        .unbind(),
                    PyBool::new(py, has_refresh_token)
                        .to_owned()
                        .into_any()
                        .unbind(),
                    PyString::new(py, &account_type).into_any().unbind(),
                    PyString::new(py, &at_probe_status_code).into_any().unbind(),
                ],
            )?
            .into_any()
            .unbind(),
        };
        items.push(obj);
    }
    Ok(PyList::new(py, items)?.into_any().unbind())
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "desktop_read_batch")?;
    sub.add_function(wrap_pyfunction!(_sanitize_raw_json_batch, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_batch_read_session_file_states, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
