"""Rust PyO3 unit `auth-password-step-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.auth_password_step

_is_login_password_step = _native._is_login_password_step

__all__ = ['_is_login_password_step']
