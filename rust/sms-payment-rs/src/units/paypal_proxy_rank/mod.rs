//! PyO3 bindings for `paypal-proxy-rank-rs`.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

use crate::pyerr::error;

pub mod port;

/// `rank_stage_proxies_json`.
#[pyfunction]
#[pyo3(
    name = "rank_stage_proxies_json",
    signature = (
        state_json,
        stage,
        proxies,
        country = None,
        checkout_proxy = None,
        now = None,
        fail_skip_after = None,
        fail_cooldown_seconds = None,
        zero_cache_ttl_seconds = None
    )
)]
fn rank_stage_proxies_json(
    py: Python<'_>,
    state_json: String,
    stage: String,
    proxies: Vec<String>,
    country: Option<String>,
    checkout_proxy: Option<String>,
    now: Option<i64>,
    fail_skip_after: Option<i64>,
    fail_cooldown_seconds: Option<i64>,
    zero_cache_ttl_seconds: Option<i64>,
) -> PyResult<Vec<String>> {
    py.detach(move || {
        port::rank_stage_proxies_json(
            state_json,
            stage,
            proxies,
            country,
            checkout_proxy,
            now,
            fail_skip_after,
            fail_cooldown_seconds,
            zero_cache_ttl_seconds,
        )
    })
    .map_err(error)
}

pub fn register(parent: &Bound<'_, PyModule>) -> PyResult<()> {
    let sub = PyModule::new(parent.py(), "paypal_proxy_rank")?;
    sub.add_function(wrap_pyfunction!(rank_stage_proxies_json, &sub)?)?;
    parent.add_submodule(&sub)?;
    Ok(())
}
