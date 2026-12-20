//! Shared PyO3 conversion, text, JWT, proxy, sanitizer, and error helpers for ``sms-*-rs`` crates.

#![forbid(unsafe_code)]

pub mod jwt;
pub mod mailbox_pool;
pub mod proxy;
pub mod pyconv;
pub mod pyerr;
pub mod pytext;
pub mod sanitize;
