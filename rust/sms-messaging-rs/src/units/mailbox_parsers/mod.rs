//! PyO3 bindings for `mailbox-parsers-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};

pub mod port;

fn events_to_py(py: Python<'_>, events: &[port::MailboxParseEvent]) -> PyResult<Py<PyAny>> {
    let mut py_events = Vec::with_capacity(events.len());
    for ev in events {
        let tup = match ev {
            port::MailboxParseEvent::Plain { line_no, message } => {
                ("plain", *line_no, message.as_str())
                    .into_pyobject(py)?
                    .into_any()
                    .unbind()
            }
            port::MailboxParseEvent::Reject {
                label,
                provider,
                line_no,
                reason,
                measured,
            } => (
                "reject",
                *line_no,
                *label,
                *provider,
                reason.as_str(),
                *measured,
            )
                .into_pyobject(py)?
                .into_any()
                .unbind(),
            port::MailboxParseEvent::Warn {
                label,
                provider,
                line_no,
                reason,
            } => ("warn", *line_no, *label, *provider, reason.as_str())
                .into_pyobject(py)?
                .into_any()
                .unbind(),
        };
        py_events.push(tup);
    }
    Ok(PyList::new(py, py_events)?.into_any().unbind())
}

/// `_parse_mailbox_pool_text`.
#[pyfunction]
#[pyo3(name = "_parse_mailbox_pool_text", signature = (text, source_path = ""))]
fn _parse_mailbox_pool_text(py: Python<'_>, text: &str, source_path: &str) -> PyResult<Py<PyAny>> {
    let (rows, events) = py.detach(|| port::_parse_mailbox_pool_text(text, source_path));
    let mut py_rows = Vec::with_capacity(rows.len());
    for row in rows {
        let tup = (
            row.email,
            row.password,
            row.login_password,
            row.refresh_token,
            row.access_token,
            row.provider,
            row.order_no,
            row.token,
            row.client_secret,
            row.auth_mode,
            row.sender_name,
            row.purchase_id,
        )
            .into_pyobject(py)?
            .into_any()
            .unbind();
        py_rows.push(tup);
    }
    let py_events = events_to_py(py, &events)?;
    Ok(PyTuple::new(
        py,
        [PyList::new(py, py_rows)?.into_any().unbind(), py_events],
    )?
    .into_any()
    .unbind())
}

/// `_parse_mailbox_password_text`.
#[pyfunction]
#[pyo3(name = "_parse_mailbox_password_text", signature = (text, source_path = ""))]
fn _parse_mailbox_password_text(
    py: Python<'_>,
    text: &str,
    source_path: &str,
) -> PyResult<Py<PyAny>> {
    let (rows, events) = py.detach(|| port::_parse_mailbox_password_text(text, source_path));
    let mut py_rows = Vec::with_capacity(rows.len());
    for row in rows {
        let tup = (row.email, row.password, row.provider, row.auth_mode)
            .into_pyobject(py)?
            .into_any()
            .unbind();
        py_rows.push(tup);
    }
    let py_events = events_to_py(py, &events)?;
    Ok(PyTuple::new(
        py,
        [PyList::new(py, py_rows)?.into_any().unbind(), py_events],
    )?
    .into_any()
    .unbind())
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "mailbox_parsers")?;
    sub.add_function(wrap_pyfunction!(_parse_mailbox_pool_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_mailbox_password_text, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
