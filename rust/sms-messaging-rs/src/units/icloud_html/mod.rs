//! PyO3 bindings for `icloud-html-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use crate::pyerr::error;
use crate::units::mail_otp::port::PickOtpError;
use crate::units::mail_otp::resolve_naive_datetime_py;

pub mod port;

/// `_strip_html_to_visible_text`.
#[pyfunction]
#[pyo3(name = "_strip_html_to_visible_text", signature = (raw_html))]
fn _strip_html_to_visible_text(py: Python<'_>, raw_html: Bound<'_, PyAny>) -> PyResult<String> {
    let raw_html: serde_json::Value = crate::pyconv::FromPy::from_py(&raw_html).map_err(error)?;
    py.detach(move || port::_strip_html_to_visible_text(raw_html))
        .map_err(error)
}

/// `_latest_mail_received_at`.
#[pyfunction]
#[pyo3(name = "_latest_mail_received_at", signature = (value))]
fn _latest_mail_received_at(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    py.detach(move || port::_latest_mail_received_at(value))
        .map_err(error)
}

/// `_decode_js_string`.
#[pyfunction]
#[pyo3(name = "_decode_js_string", signature = (raw))]
fn _decode_js_string(py: Python<'_>, raw: String) -> PyResult<String> {
    py.detach(move || port::_decode_js_string(raw))
        .map_err(error)
}

fn _with_message_limit_inner(url: String, limit: Bound<'_, PyAny>) -> Result<String, String> {
    let limit: serde_json::Value = crate::pyconv::FromPy::from_py(&limit)?;
    let out = port::_with_message_limit(url, limit)?;
    Ok(out)
}

/// `_with_message_limit`.
#[pyfunction]
#[pyo3(name = "_with_message_limit", signature = (url, limit))]
fn _with_message_limit(url: String, limit: Bound<'_, PyAny>) -> PyResult<String> {
    _with_message_limit_inner(url, limit).map_err(error)
}

fn _same_origin_inner(base_url: String, candidate_url: String) -> Result<bool, String> {
    let out = port::_same_origin(base_url, candidate_url)?;
    Ok(out)
}

/// `_same_origin`.
#[pyfunction]
#[pyo3(name = "_same_origin", signature = (base_url, candidate_url))]
fn _same_origin(base_url: String, candidate_url: String) -> PyResult<bool> {
    _same_origin_inner(base_url, candidate_url).map_err(error)
}

fn _extract_url_credentials_inner(
    url: String,
    fallback_email: String,
) -> Result<(String, String, bool), String> {
    let out = port::_extract_url_credentials(url, fallback_email)?;
    Ok(out)
}

/// `_extract_url_credentials`.
#[pyfunction]
#[pyo3(name = "_extract_url_credentials", signature = (url, fallback_email))]
fn _extract_url_credentials(
    py: Python<'_>,
    url: String,
    fallback_email: String,
) -> PyResult<Py<PyAny>> {
    _extract_url_credentials_inner(url, fallback_email)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn _yangyang_api_paths_inner(text: String) -> Result<Option<(String, String, String)>, String> {
    let out = port::_yangyang_api_paths(text)?;
    Ok(out)
}

/// `_yangyang_api_paths`.
#[pyfunction]
#[pyo3(name = "_yangyang_api_paths", signature = (text))]
fn _yangyang_api_paths(py: Python<'_>, text: String) -> PyResult<Py<PyAny>> {
    _yangyang_api_paths_inner(text)
        .map_err(error)
        .and_then(|v| crate::pyconv::ToPy::to_py(&v, py))
}

fn icloud_messages_to_py(
    py: Python<'_>,
    messages: Vec<port::IcloudMessage>,
) -> PyResult<Py<PyAny>> {
    let k_id = intern!(py, "id");
    let k_subject = intern!(py, "subject");
    let k_from = intern!(py, "from");
    let k_received = intern!(py, "receivedDateTime");
    let k_preview = intern!(py, "bodyPreview");
    let k_body = intern!(py, "body");
    let k_content = intern!(py, "content");
    let k_to = intern!(py, "toRecipients");
    let k_ea = intern!(py, "emailAddress");
    let k_addr = intern!(py, "address");

    let mut out = Vec::with_capacity(messages.len());
    for msg in messages {
        let d = PyDict::new(py);
        d.set_item(k_id, msg.id)?;
        d.set_item(k_subject, msg.subject)?;
        d.set_item(k_from, msg.sender)?;
        d.set_item(k_received, msg.received_datetime)?;
        d.set_item(k_preview, msg.body_preview)?;
        let body_d = PyDict::new(py);
        body_d.set_item(k_content, msg.body_content)?;
        d.set_item(k_body, body_d)?;
        let ea_d = PyDict::new(py);
        ea_d.set_item(k_addr, msg.to_email)?;
        let rcpt_d = PyDict::new(py);
        rcpt_d.set_item(k_ea, ea_d)?;
        d.set_item(k_to, PyList::new(py, [rcpt_d])?)?;
        out.push(d.into_any().unbind());
    }
    Ok(PyList::new(py, out)?.into_any().unbind())
}

/// `_parse_card_messages`.
#[pyfunction]
#[pyo3(name = "_parse_card_messages", signature = (text, email, limit = 25))]
fn _parse_card_messages(
    py: Python<'_>,
    text: &str,
    email: &str,
    limit: i64,
) -> PyResult<Py<PyAny>> {
    let fast = py.detach(|| {
        port::parse_card_messages_with_resolver(text, email, limit, |_| {
            Err(PickOtpError::NeedNaiveFallback)
        })
    });
    let msgs = match fast {
        Ok(v) => v,
        Err(PickOtpError::NeedNaiveFallback) => {
            port::parse_card_messages_with_resolver(text, email, limit, |dt| {
                resolve_naive_datetime_py(py, dt)
            })
            .map_err(|e| match e {
                PickOtpError::Message(m) => error(m),
                PickOtpError::NeedNaiveFallback => error("ValueError: naive datetime".to_string()),
            })?
        }
        Err(PickOtpError::Message(m)) => return Err(error(m)),
    };
    icloud_messages_to_py(py, msgs)
}

/// `_parse_generic_html_messages`.
#[pyfunction]
#[pyo3(name = "_parse_generic_html_messages", signature = (text, email, limit = 25))]
fn _parse_generic_html_messages(
    py: Python<'_>,
    text: &str,
    email: &str,
    limit: i64,
) -> PyResult<Py<PyAny>> {
    let _ = limit;
    let fast = py.detach(|| {
        port::parse_generic_html_messages_with_resolver(text, email, |_| {
            Err(PickOtpError::NeedNaiveFallback)
        })
    });
    let msgs = match fast {
        Ok(v) => v,
        Err(PickOtpError::NeedNaiveFallback) => {
            port::parse_generic_html_messages_with_resolver(text, email, |dt| {
                resolve_naive_datetime_py(py, dt)
            })
            .map_err(|e| match e {
                PickOtpError::Message(m) => error(m),
                PickOtpError::NeedNaiveFallback => error("ValueError: naive datetime".to_string()),
            })?
        }
        Err(PickOtpError::Message(m)) => return Err(error(m)),
    };
    icloud_messages_to_py(py, msgs)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "icloud_html")?;
    sub.add_function(wrap_pyfunction!(_strip_html_to_visible_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_latest_mail_received_at, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_decode_js_string, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_with_message_limit, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_same_origin, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_extract_url_credentials, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_yangyang_api_paths, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_card_messages, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_generic_html_messages, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
