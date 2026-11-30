"""Rust PyO3 unit `account-lifecycle-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.account_lifecycle

_email_core = _native._email_core

__all__ = ['_email_core']
