//! PyO3 bindings for `mail-otp-rs`.

#![allow(clippy::too_many_arguments)]

use std::collections::HashSet;

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::PyDict;

use crate::pyerr::error;

pub mod port;

pub(crate) fn resolve_naive_datetime_py(
    py: Python<'_>,
    dt: port::ParsedDateTime,
) -> Result<i64, port::PickOtpError> {
    let dt_mod = py
        .import("datetime")
        .map_err(|e| port::PickOtpError::Message(format!("RuntimeError: {e}")))?;
    let dt_cls = dt_mod
        .getattr("datetime")
        .map_err(|e| port::PickOtpError::Message(format!("RuntimeError: {e}")))?;
    let obj = dt_cls
        .call1((
            dt.year,
            dt.month,
            dt.day,
            dt.hour,
            dt.minute,
            dt.second,
            dt.microsecond,
        ))
        .map_err(|e| port::PickOtpError::Message(format!("ValueError: {e}")))?;
    let ts: f64 = obj
        .call_method0("timestamp")
        .and_then(|v| v.extract::<f64>())
        .map_err(|e| port::PickOtpError::Message(format!("ValueError: {e}")))?;
    Ok(ts as i64)
}

fn _extract_otp_from_text_inner(text: Bound<'_, PyAny>) -> Result<String, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::_extract_otp_from_text(text)?;
    Ok(out)
}

/// `_extract_otp_from_text`.
#[pyfunction]
#[pyo3(name = "_extract_otp_from_text", signature = (text))]
fn _extract_otp_from_text(text: Bound<'_, PyAny>) -> PyResult<String> {
    _extract_otp_from_text_inner(text).map_err(error)
}

fn _looks_fake_otp_context_inner(lowered_text: Bound<'_, PyAny>) -> Result<bool, String> {
    let lowered_text: serde_json::Value = crate::pyconv::FromPy::from_py(&lowered_text)?;
    let out = port::_looks_fake_otp_context(lowered_text)?;
    Ok(out)
}

/// `_looks_fake_otp_context`.
#[pyfunction]
#[pyo3(name = "_looks_fake_otp_context", signature = (lowered_text))]
fn _looks_fake_otp_context(lowered_text: Bound<'_, PyAny>) -> PyResult<bool> {
    _looks_fake_otp_context_inner(lowered_text).map_err(error)
}

fn _message_looks_fake_otp_noise_inner(text: Bound<'_, PyAny>) -> Result<bool, String> {
    let text: serde_json::Value = crate::pyconv::FromPy::from_py(&text)?;
    let out = port::_message_looks_fake_otp_noise(text)?;
    Ok(out)
}

/// `_message_looks_fake_otp_noise`.
#[pyfunction]
#[pyo3(name = "_message_looks_fake_otp_noise", signature = (text))]
fn _message_looks_fake_otp_noise(text: Bound<'_, PyAny>) -> PyResult<bool> {
    _message_looks_fake_otp_noise_inner(text).map_err(error)
}

fn extract_string_set(obj: Option<&Bound<'_, PyAny>>) -> PyResult<HashSet<String>> {
    let mut out = HashSet::new();
    let Some(val) = obj else {
        return Ok(out);
    };
    if val.is_none() {
        return Ok(out);
    }
    for item in val.try_iter()? {
        let elem = item?;
        if let Ok(s) = elem.extract::<String>() {
            let trimmed = s.trim();
            if !trimmed.is_empty() {
                out.insert(trimmed.to_string());
            }
        } else if !elem.is_none() {
            let s = elem.str()?.to_string_lossy().trim().to_string();
            if !s.is_empty() {
                out.insert(s);
            }
        }
    }
    Ok(out)
}

/// `pick_latest_otp_candidate`.
#[pyfunction]
#[pyo3(
    name = "pick_latest_otp_candidate",
    signature = (
        messages,
        mailbox_email = "",
        requires_sender_filter = false,
        keyword = "",
        issued_after_unix = 0,
        seen_message_ids = None,
        seen_message_received_ts = 0,
        excluded_otps = None
    )
)]
fn pick_latest_otp_candidate(
    py: Python<'_>,
    messages: &Bound<'_, PyAny>,
    mailbox_email: &str,
    requires_sender_filter: bool,
    keyword: &str,
    issued_after_unix: i64,
    seen_message_ids: Option<&Bound<'_, PyAny>>,
    seen_message_received_ts: i64,
    excluded_otps: Option<&Bound<'_, PyAny>>,
) -> PyResult<Py<PyAny>> {
    if messages.is_none() {
        return Ok(py.None());
    }
    let mut parsed_msgs: Vec<serde_json::Value> = Vec::new();
    for item in messages.try_iter()? {
        let elem = item?;
        let val = crate::pyconv::from_py(&elem).map_err(error)?;
        parsed_msgs.push(val);
    }
    let seen_ids = extract_string_set(seen_message_ids)?;
    let excluded = extract_string_set(excluded_otps)?;

    let fast = py.detach(|| {
        port::pick_latest_otp_candidate_with_resolver(
            &parsed_msgs,
            mailbox_email,
            requires_sender_filter,
            keyword,
            issued_after_unix,
            &seen_ids,
            seen_message_received_ts,
            &excluded,
            |_| Err(port::PickOtpError::NeedNaiveFallback),
        )
    });
    let picked = match fast {
        Ok(res) => res,
        Err(port::PickOtpError::NeedNaiveFallback) => {
            port::pick_latest_otp_candidate_with_resolver(
                &parsed_msgs,
                mailbox_email,
                requires_sender_filter,
                keyword,
                issued_after_unix,
                &seen_ids,
                seen_message_received_ts,
                &excluded,
                |dt| resolve_naive_datetime_py(py, dt),
            )
            .map_err(|e| match e {
                port::PickOtpError::Message(m) => error(m),
                port::PickOtpError::NeedNaiveFallback => {
                    error("ValueError: naive datetime".to_string())
                }
            })?
        }
        Err(port::PickOtpError::Message(m)) => return Err(error(m)),
    };
    match picked {
        None => Ok(py.None()),
        Some(cand) => {
            let d = PyDict::new(py);
            d.set_item(intern!(py, "otp"), cand.otp)?;
            d.set_item(intern!(py, "id"), cand.id)?;
            d.set_item(intern!(py, "received_ts"), cand.received_ts)?;
            Ok(d.into_any().unbind())
        }
    }
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "mail_otp")?;
    sub.add_function(wrap_pyfunction!(_extract_otp_from_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_looks_fake_otp_context, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_message_looks_fake_otp_noise, &sub)?)?;
    sub.add_function(wrap_pyfunction!(pick_latest_otp_candidate, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
