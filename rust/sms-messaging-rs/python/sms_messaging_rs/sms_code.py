"""Rust PyO3 unit `sms-code-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.sms_code

_extract_sms_code = _native._extract_sms_code

__all__ = ['_extract_sms_code']
