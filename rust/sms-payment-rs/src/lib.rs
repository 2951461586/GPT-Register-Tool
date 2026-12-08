//! Consolidated Rust PyO3 hot-path extensions for payment, pay_link, and PayPal protocol units.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

pub use sms_py_common::{pyconv, pyerr};
pub mod units;

#[pymodule]
#[pyo3(name = "_native")]
fn native_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    units::batch_report_parse::register(m)?;
    units::capability_browser_parse::register(m)?;
    units::checkout_contract_parse::register(m)?;
    units::extract_server_parse::register(m)?;
    units::pay_link_normalize::register(m)?;
    units::payment_capability_parse::register(m)?;
    units::payment_wire::register(m)?;
    units::paypal_auth_queue::register(m)?;
    units::paypal_config_picker::register(m)?;
    units::paypal_dom::register(m)?;
    units::paypal_proxy_parse::register(m)?;
    units::paypal_proxy_rank::register(m)?;
    units::paypal_reverse_html::register(m)?;
    units::pp_link_helpers::register(m)?;
    units::protocol_payment::register(m)?;
    units::qualification_batch_parse::register(m)?;
    units::qualification_parse::register(m)?;
    units::qualification_states::register(m)?;
    units::team_trial::register(m)?;
    Ok(())
}
