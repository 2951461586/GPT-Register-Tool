//! Consolidated Rust PyO3 hot-path extensions for registration, auth_flow, sentinel, and browser units.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

pub use sms_py_common::{pyconv, pyerr};
pub mod units;

#[pymodule]
#[pyo3(name = "_native")]
fn native_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    units::account_stages_url::register(m)?;
    units::auth_flow_steps::register(m)?;
    units::auth_password_step::register(m)?;
    units::batch_proxy::register(m)?;
    units::browser_fingerprint_validate::register(m)?;
    units::browser_flow_decisions::register(m)?;
    units::browser_flow_dom::register(m)?;
    units::browser_flow_recovery::register(m)?;
    units::browser_flow_session::register(m)?;
    units::captcha_config::register(m)?;
    units::data_saver::register(m)?;
    units::playwright_proxy::register(m)?;
    units::profile_reclaim::register(m)?;
    units::registration_device_seed::register(m)?;
    units::registration_funnel::register(m)?;
    units::registration_quality::register(m)?;
    units::sentinel_client_digest::register(m)?;
    units::sentinel_device_check::register(m)?;
    units::sentinel_runner_parse::register(m)?;
    units::sentinel_tokens::register(m)?;
    Ok(())
}
