//! Consolidated Rust PyO3 hot-path extensions for accounts, sessions, store, importers, and codex units.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

pub use sms_py_common::{pyconv, pyerr};
pub mod units;

#[pymodule]
#[pyo3(name = "_native")]
fn native_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    units::account_2fa_reauth::register(m)?;
    units::account_identity::register(m)?;
    units::account_inspection::register(m)?;
    units::account_lifecycle::register(m)?;
    units::account_promotion_parse::register(m)?;
    units::account_promotion_url::register(m)?;
    units::account_recovery::register(m)?;
    units::account_scan_jwt::register(m)?;
    units::account_terminal::register(m)?;
    units::agent_identity_jwt::register(m)?;
    units::codex_jwt::register(m)?;
    units::codex_oauth_jwt::register(m)?;
    units::codex_oauth_stage::register(m)?;
    units::cpa_classify::register(m)?;
    units::desktop_read_batch::register(m)?;
    units::liveness_parse::register(m)?;
    units::recovery_state_classify::register(m)?;
    units::session_builder::register(m)?;
    units::session_converter::register(m)?;
    units::session_refresh_parse::register(m)?;
    units::store_normalize::register(m)?;
    units::sub2api_parse::register(m)?;
    units::wham_usage::register(m)?;
    Ok(())
}
