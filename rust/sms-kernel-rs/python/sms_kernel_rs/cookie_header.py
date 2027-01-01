"""Rust PyO3 unit `cookie-header-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.cookie_header

session_token_from_cookie = _native.session_token_from_cookie

__all__ = ['session_token_from_cookie']
