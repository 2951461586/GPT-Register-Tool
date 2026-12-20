//! PyO3 bindings for `checkout-contract-parse-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;
use pyo3::types::PyTuple;

use crate::pyerr::error;

pub mod port;

/// `extract_stripe_capability_evidence`.
#[pyfunction]
#[pyo3(
    name = "extract_stripe_capability_evidence",
    signature = (payload, fallback_currency = None)
)]
fn extract_stripe_capability_evidence(
    py: Python<'_>,
    payload: &Bound<'_, PyAny>,
    fallback_currency: Option<&str>,
) -> PyResult<Py<PyAny>> {
    let val = crate::pyconv::from_py(payload).map_err(error)?;
    // Python's original does ``str(fallback_currency or "")``, so None is the
    // empty string (the 2026-12-20 recorded-case expansion passed None).
    let fallback_currency = fallback_currency.unwrap_or("");
    let out = py
        .detach(|| port::extract_stripe_capability_evidence(&val, fallback_currency))
        .map_err(error)?;

    let methods = PyTuple::new(py, &out.payment_method_types)?;
    let ordered = PyTuple::new(py, &out.ordered_payment_method_types)?;
    let custom = PyTuple::new(py, &out.custom_payment_methods)?;
    let breakdown = (
        out.discount_breakdown.0,
        out.discount_breakdown.1,
        out.discount_breakdown.2,
    )
        .into_pyobject(py)?;
    let obs_items: Vec<Py<PyAny>> = out
        .amount_observations
        .into_iter()
        .map(|(k, v)| Ok((k, v).into_pyobject(py)?.into_any().unbind()))
        .collect::<PyResult<_>>()?;
    let observations = PyTuple::new(py, obs_items)?;

    let tup = (
        out.amount_minor,
        out.currency,
        out.currency_present,
        methods,
        ordered,
        custom,
        out.offer_state,
        breakdown,
        observations,
    )
        .into_pyobject(py)?
        .into_any()
        .unbind();
    Ok(tup)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "checkout_contract_parse")?;
    sub.add_function(wrap_pyfunction!(extract_stripe_capability_evidence, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
