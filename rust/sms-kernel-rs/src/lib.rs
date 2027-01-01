//! Consolidated Rust PyO3 hot-path extensions for kernel, transport, proxy, and telemetry units.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

pub use sms_py_common::{pyconv, pyerr};
pub mod units;

#[pymodule]
#[pyo3(name = "_native")]
fn native_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    units::auth_headers::register(m)?;
    units::auth_wire::register(m)?;
    units::cookie_header::register(m)?;
    units::env_loader::register(m)?;
    units::error_classification::register(m)?;
    units::geo_payload_parse::register(m)?;
    units::http_client_parse::register(m)?;
    units::http_utils::register(m)?;
    units::normalize_proxy_url::register(m)?;
    units::operation_journal::register(m)?;
    units::proxy_bridge_parse::register(m)?;
    units::proxy_edge_probe::register(m)?;
    units::proxy_health_rank::register(m)?;
    units::proxy_routing::register(m)?;
    units::proxy_screening::register(m)?;
    units::registration_policy::register(m)?;
    units::sanitize_text::register(m)?;
    units::stage_proxy_key::register(m)?;
    units::tls_fingerprint::register(m)?;
    units::token_telemetry::register(m)?;
    Ok(())
}
