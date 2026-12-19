"""Rust PyO3 unit `browser-fingerprint-validate-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.browser_fingerprint_validate

validate_browser_profile = _native.validate_browser_profile

__all__ = ['validate_browser_profile']
