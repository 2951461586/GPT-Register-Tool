//! PyO3 bindings for `cfworker-html-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};

use crate::pyerr::error;

pub mod port;

/// `_strip_leading_css`.
#[pyfunction]
#[pyo3(name = "_strip_leading_css", signature = (value))]
fn _strip_leading_css(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    py.detach(move || port::_strip_leading_css(value))
        .map_err(error)
}

/// `_display_text`.
#[pyfunction]
#[pyo3(name = "_display_text", signature = (value))]
fn _display_text(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<String> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    py.detach(move || port::_display_text(value)).map_err(error)
}

/// `_extract_emails`.
#[pyfunction]
#[pyo3(name = "_extract_emails", signature = (data, domain=String::from("")))]
fn _extract_emails(
    py: Python<'_>,
    data: Bound<'_, PyAny>,
    domain: String,
) -> PyResult<Vec<String>> {
    let data: serde_json::Value = crate::pyconv::FromPy::from_py(&data).map_err(error)?;
    py.detach(move || port::_extract_emails(data, domain))
        .map_err(error)
}

/// `_decode_rfc822_body`.
#[pyfunction]
#[pyo3(name = "_decode_rfc822_body", signature = (raw))]
fn _decode_rfc822_body(py: Python<'_>, raw: String) -> PyResult<Option<String>> {
    py.detach(move || crate::units::imap_rfc822_parse::port::decode_rfc822_body(raw))
        .map_err(error)
}

fn decode_rfc2047_py(py: Python<'_>, raw: &str) -> String {
    let Ok(hdr_mod) = py.import("email.header") else {
        return raw.to_string();
    };
    let Ok(decoded) = hdr_mod.call_method1("decode_header", (raw,)) else {
        return raw.to_string();
    };
    let Ok(made) = hdr_mod.call_method1("make_header", (decoded,)) else {
        return raw.to_string();
    };
    made.str()
        .map(|s| s.to_string_lossy().into_owned())
        .unwrap_or_else(|_| raw.to_string())
}

/// `_normalize_cfworker_messages`.
#[pyfunction]
#[pyo3(
    name = "_normalize_cfworker_messages",
    signature = (messages, email = "", allow_missing_recipient = false, filter_mailbox = true, limit = 0)
)]
fn _normalize_cfworker_messages(
    py: Python<'_>,
    messages: &Bound<'_, PyAny>,
    email: &str,
    allow_missing_recipient: bool,
    filter_mailbox: bool,
    limit: usize,
) -> PyResult<Py<PyAny>> {
    // Python iterates ``messages or ()``: any falsy value (None, 0, False, "",
    // []) is an empty batch, while a truthy non-iterable still raises TypeError.
    if !messages.is_truthy()? {
        return Ok(PyList::empty(py).into_any().unbind());
    }
    let mut parsed_msgs = Vec::new();
    for item in messages.try_iter()? {
        let elem = item?;
        parsed_msgs.push(crate::pyconv::from_py(&elem).map_err(error)?);
    }
    let result = py
        .detach(|| {
            port::_normalize_cfworker_messages(
                &parsed_msgs,
                email,
                allow_missing_recipient,
                filter_mailbox,
                limit,
            )
        })
        .map_err(error)?;
    let Some(items) = result else {
        return Ok(py.None());
    };

    let k_id = intern!(py, "id");
    let k_received = intern!(py, "receivedDateTime");
    let k_from = intern!(py, "from");
    let k_ea = intern!(py, "emailAddress");
    let k_addr = intern!(py, "address");
    let k_subject = intern!(py, "subject");
    let k_preview = intern!(py, "bodyPreview");
    let k_body = intern!(py, "body");
    let k_content = intern!(py, "content");
    let k_to = intern!(py, "toRecipients");

    let mut out = Vec::with_capacity(items.len());
    for item in items {
        let subject = if item.subject_needs_py_decode {
            decode_rfc2047_py(py, &item.subject)
        } else {
            item.subject
        };
        let d = PyDict::new(py);
        d.set_item(k_id, item.id)?;
        d.set_item(k_received, item.received_datetime)?;
        let from_ea = PyDict::new(py);
        from_ea.set_item(k_addr, item.from_address)?;
        let from_d = PyDict::new(py);
        from_d.set_item(k_ea, from_ea)?;
        d.set_item(k_from, from_d)?;
        d.set_item(k_subject, subject)?;
        d.set_item(k_preview, item.body_preview)?;
        let body_d = PyDict::new(py);
        body_d.set_item(k_content, item.body_content)?;
        d.set_item(k_body, body_d)?;
        let mut rcpts = Vec::with_capacity(item.recipients.len());
        for addr in item.recipients {
            let ea = PyDict::new(py);
            ea.set_item(k_addr, addr)?;
            let r = PyDict::new(py);
            r.set_item(k_ea, ea)?;
            rcpts.push(r.into_any().unbind());
        }
        d.set_item(k_to, PyList::new(py, rcpts)?)?;
        out.push(d.into_any().unbind());
    }
    Ok(PyList::new(py, out)?.into_any().unbind())
}

/// `_emails_from_value`.
#[pyfunction]
#[pyo3(name = "_emails_from_value", signature = (value))]
fn _emails_from_value(py: Python<'_>, value: Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let value: serde_json::Value = crate::pyconv::FromPy::from_py(&value).map_err(error)?;
    py.detach(move || port::_emails_from_value(value))
        .map_err(error)
}

/// `_message_recipients`.
#[pyfunction]
#[pyo3(name = "_message_recipients", signature = (msg))]
fn _message_recipients(py: Python<'_>, msg: Bound<'_, PyAny>) -> PyResult<Vec<String>> {
    let msg: serde_json::Value = crate::pyconv::FromPy::from_py(&msg).map_err(error)?;
    py.detach(move || port::_message_recipients(msg)).map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "cfworker_html")?;
    sub.add_function(wrap_pyfunction!(_strip_leading_css, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_display_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_extract_emails, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_decode_rfc822_body, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_normalize_cfworker_messages, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_emails_from_value, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_message_recipients, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
