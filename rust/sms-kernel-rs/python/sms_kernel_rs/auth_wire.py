"""Rust PyO3 unit `auth-wire-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.auth_wire

_is_existing_login_redirect = _native._is_existing_login_redirect

__all__ = ['_is_existing_login_redirect']
