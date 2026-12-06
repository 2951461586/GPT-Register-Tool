//! Consolidated Rust PyO3 hot-path extensions for mailbox HTML/OTP and SMS/phone provider units.

#![allow(clippy::too_many_arguments)]

use pyo3::prelude::*;

pub use sms_py_common::{pyconv, pyerr};
pub mod html_common;
pub mod units;

#[pymodule]
#[pyo3(name = "_native")]
fn native_module(m: &Bound<'_, PyModule>) -> PyResult<()> {
    units::cfworker_html::register(m)?;
    units::gmail_html::register(m)?;
    units::icloud_html::register(m)?;
    units::imap_rfc822_parse::register(m)?;
    units::mail_otp::register(m)?;
    units::mailbox_parsers::register(m)?;
    units::nexsms_phone::register(m)?;
    units::phone_proxy::register(m)?;
    units::sms_code::register(m)?;
    units::smsbower_phone::register(m)?;
    Ok(())
}
