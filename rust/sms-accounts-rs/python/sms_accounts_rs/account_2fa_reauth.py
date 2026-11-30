"""Rust PyO3 unit `account-2fa-reauth-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.account_2fa_reauth

_needs_reauth = _native._needs_reauth

__all__ = ['_needs_reauth']
