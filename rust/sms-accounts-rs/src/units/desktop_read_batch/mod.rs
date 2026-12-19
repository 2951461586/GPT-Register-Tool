//! PyO3 bindings for `desktop-read-batch-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::intern;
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

/// `_parse_mailbox_pool_text`.
///
/// Returns `(rows, emit_lines)` where `rows` are desktop pool-line payload dicts and
/// `emit_lines` are `(line_no, raw_line)` pairs that triggered a repair/warn/skip log.
#[pyfunction]
#[pyo3(name = "_parse_mailbox_pool_text", signature = (text, source_path=""))]
fn _parse_mailbox_pool_text(py: Python<'_>, text: &str, source_path: &str) -> PyResult<Py<PyAny>> {
    let (rows, events) = py.detach(|| port::_parse_mailbox_pool_text(text, source_path));

    let k_line_no = intern!(py, "line_no");
    let k_raw_line = intern!(py, "raw_line");
    let k_email = intern!(py, "email");
    let k_provider = intern!(py, "provider");
    let k_token = intern!(py, "token");
    let k_client_id = intern!(py, "client_id");
    let k_password = intern!(py, "password");
    let k_login_password = intern!(py, "login_password");
    let k_refresh_token = intern!(py, "refresh_token");
    let k_access_token = intern!(py, "access_token");
    let k_client_secret = intern!(py, "client_secret");
    let k_auth_mode = intern!(py, "auth_mode");
    let k_order_no = intern!(py, "order_no");
    let k_purchase_id = intern!(py, "purchase_id");
    let k_sender_name = intern!(py, "sender_name");

    let mut py_rows = Vec::with_capacity(rows.len());
    for row in &rows {
        let d = PyDict::new(py);
        d.set_item(k_line_no, row.line_no)?;
        d.set_item(k_raw_line, &row.raw_line)?;
        d.set_item(k_email, &row.email)?;
        d.set_item(k_provider, &row.provider)?;
        d.set_item(k_token, &row.token)?;
        d.set_item(k_client_id, &row.client_id)?;
        d.set_item(k_password, &row.password)?;
        d.set_item(k_login_password, &row.login_password)?;
        d.set_item(k_refresh_token, &row.refresh_token)?;
        d.set_item(k_access_token, &row.access_token)?;
        d.set_item(k_client_secret, &row.client_secret)?;
        d.set_item(k_auth_mode, &row.auth_mode)?;
        d.set_item(k_order_no, &row.order_no)?;
        d.set_item(k_purchase_id, &row.purchase_id)?;
        d.set_item(k_sender_name, &row.sender_name)?;
        py_rows.push(d.into_any().unbind());
    }

    let mut py_events = Vec::with_capacity(events.len());
    for ev in &events {
        let tup = match ev {
            port::PoolParseEvent::Plain { line_no, message } => {
                ("plain", *line_no, message.as_str())
                    .into_pyobject(py)?
                    .into_any()
                    .unbind()
            }
            port::PoolParseEvent::Reject {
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
            port::PoolParseEvent::Warn {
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

    Ok(PyTuple::new(
        py,
        [
            PyList::new(py, py_rows)?.into_any().unbind(),
            PyList::new(py, py_events)?.into_any().unbind(),
        ],
    )?
    .into_any()
    .unbind())
}

#[inline]
fn py_dict_nested<'py>(
    root: &Bound<'py, PyDict>,
    k1: &Bound<'py, PyString>,
    k2: Option<&Bound<'py, PyString>>,
) -> Option<Bound<'py, PyAny>> {
    let first = root.get_item(k1).ok()??;
    match k2 {
        None => Some(first),
        Some(sub_key) => {
            let sub = first.cast::<PyDict>().ok()?;
            sub.get_item(sub_key).ok()?
        }
    }
}

#[inline]
fn py_str_trimmed(obj: Option<Bound<'_, PyAny>>) -> String {
    let Some(val) = obj else {
        return String::new();
    };
    if !val.is_truthy().unwrap_or(false) {
        return String::new();
    }
    if let Ok(s) = val.extract::<String>() {
        return crate::units::store_normalize::port::trim_py_whitespace(&s).to_string();
    }
    val.str()
        .map(|s| {
            let owned = s.to_string_lossy();
            crate::units::store_normalize::port::trim_py_whitespace(&owned).to_string()
        })
        .unwrap_or_default()
}

#[inline]
fn py_numeric_ts(obj: Option<Bound<'_, PyAny>>) -> f64 {
    let Some(val) = obj else {
        return 0.0;
    };
    if !val.is_truthy().unwrap_or(false) {
        return 0.0;
    }
    if val.is_instance_of::<PyBool>() {
        return 1.0;
    }
    if let Ok(f) = val.extract::<f64>() {
        return f;
    }
    if let Ok(s) = val.extract::<String>() {
        return crate::units::store_normalize::port::trim_py_whitespace(&s)
            .parse::<f64>()
            .unwrap_or(0.0);
    }
    0.0
}

/// `_access_token_probe_status_code` directly on a Python `dict`.
#[pyfunction]
#[pyo3(name = "_access_token_probe_status_code", signature = (data))]
fn _access_token_probe_status_code(py: Python<'_>, data: &Bound<'_, PyAny>) -> PyResult<String> {
    let Ok(root) = data.cast::<PyDict>() else {
        return Ok(String::new());
    };
    let k_account_scan = intern!(py, "account_scan");
    let k_token_probe = intern!(py, "token_probe");
    let k_account_scan_updated_at = intern!(py, "account_scan_updated_at");
    let k_updated_at = intern!(py, "updated_at");
    let k_scan = intern!(py, "scan");
    let k_scan_updated_at = intern!(py, "scan_updated_at");
    let k_quota = intern!(py, "quota");
    let k_last_result = intern!(py, "last_result");
    let k_quota_updated_at = intern!(py, "quota_updated_at");
    let k_status_code = intern!(py, "status_code");
    let k_status = intern!(py, "status");

    #[allow(clippy::type_complexity)]
    let sources: [(
        Option<Bound<'_, PyAny>>,
        Option<Bound<'_, PyAny>>,
        Option<Bound<'_, PyAny>>,
        i32,
    ); 4] = [
        (
            py_dict_nested(root, k_account_scan, Some(k_token_probe)),
            py_dict_nested(root, k_account_scan_updated_at, None),
            py_dict_nested(root, k_account_scan, Some(k_updated_at)),
            4,
        ),
        (
            py_dict_nested(root, k_token_probe, None),
            py_dict_nested(root, k_token_probe, Some(k_updated_at)),
            None,
            3,
        ),
        (
            py_dict_nested(root, k_scan, Some(k_token_probe)),
            py_dict_nested(root, k_scan_updated_at, None),
            py_dict_nested(root, k_scan, Some(k_updated_at)),
            2,
        ),
        (
            py_dict_nested(root, k_quota, Some(k_last_result)),
            py_dict_nested(root, k_quota_updated_at, None),
            py_dict_nested(root, k_quota, Some(k_updated_at)),
            1,
        ),
    ];

    let mut best: Option<(f64, i32, String)> = None;
    for (probe_opt, primary_ts, fallback_ts, priority) in sources {
        let Some(probe_any) = probe_opt else {
            continue;
        };
        let Ok(probe) = probe_any.cast::<PyDict>() else {
            continue;
        };
        let mut code = py_str_trimmed(probe.get_item(k_status_code).ok().flatten());
        if code.is_empty() {
            let st = py_str_trimmed(probe.get_item(k_status).ok().flatten());
            if st.eq_ignore_ascii_case("token_invalid") {
                code = "401".to_string();
            }
        }
        if code.is_empty() {
            continue;
        }
        let mut ts = py_numeric_ts(primary_ts);
        if ts == 0.0 && fallback_ts.is_some() {
            ts = py_numeric_ts(fallback_ts);
        }
        let better = match &best {
            None => true,
            Some((best_ts, best_prio, _)) => {
                ts > *best_ts || (ts == *best_ts && priority > *best_prio)
            }
        };
        if better {
            best = Some((ts, priority, code));
        }
    }
    Ok(best.map(|(_, _, c)| c).unwrap_or_default())
}

/// `_extract_desktop_row_bundle_batch`.
#[pyfunction]
#[pyo3(
    name = "_extract_desktop_row_bundle_batch",
    signature = (raw_jsons, include_session = false)
)]
fn _extract_desktop_row_bundle_batch(
    py: Python<'_>,
    raw_jsons: Vec<String>,
    include_session: bool,
) -> PyResult<Py<PyAny>> {
    let bundles = py
        .detach(|| port::_extract_desktop_row_bundle_batch(&raw_jsons, include_session))
        .map_err(error)?;

    let k_at_probe = intern!(py, "at_probe_status_code");
    let k_promo_status = intern!(py, "promotion_status");
    let k_promo_state = intern!(py, "promotion_state");
    let k_has_trial = intern!(py, "has_team_trial");
    let k_trial_elig = intern!(py, "team_trial_eligible");
    let k_trial_state = intern!(py, "team_trial_state");
    let k_qual_disp = intern!(py, "payment_qualification_display");
    let k_qual_state = intern!(py, "payment_qualification_state");
    let k_imported = intern!(py, "imported_status");
    let k_paypal = intern!(py, "paypal_amount");
    let k_identity = intern!(py, "identity_subset");
    let k_sanitized = intern!(py, "sanitized_session");

    let mut items = Vec::with_capacity(bundles.len());
    for bundle in bundles {
        let d = PyDict::new(py);
        d.set_item(k_at_probe, bundle.at_probe_status_code)?;
        d.set_item(k_promo_status, bundle.promotion_status)?;
        d.set_item(k_promo_state, bundle.promotion_state)?;
        d.set_item(k_has_trial, bundle.has_team_trial)?;
        d.set_item(k_trial_elig, bundle.team_trial_eligible)?;
        d.set_item(k_trial_state, bundle.team_trial_state)?;
        d.set_item(k_qual_disp, bundle.payment_qualification_display)?;
        d.set_item(k_qual_state, bundle.payment_qualification_state)?;
        d.set_item(k_imported, bundle.imported_status)?;
        d.set_item(k_paypal, bundle.paypal_amount)?;
        let id_dict = PyDict::new(py);
        for (k, v) in &bundle.identity_subset {
            id_dict.set_item(k, json_value_to_py(py, v)?)?;
        }
        d.set_item(k_identity, id_dict)?;
        if let Some(ref sanitized) = bundle.sanitized_session {
            d.set_item(k_sanitized, json_value_to_py(py, sanitized)?)?;
        } else {
            d.set_item(k_sanitized, py.None())?;
        }
        items.push(d.into_any().unbind());
    }
    Ok(PyList::new(py, items)?.into_any().unbind())
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "desktop_read_batch")?;
    sub.add_function(wrap_pyfunction!(_sanitize_raw_json_batch, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_batch_read_session_file_states, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_parse_mailbox_pool_text, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_access_token_probe_status_code, &sub)?)?;
    sub.add_function(wrap_pyfunction!(_extract_desktop_row_bundle_batch, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
