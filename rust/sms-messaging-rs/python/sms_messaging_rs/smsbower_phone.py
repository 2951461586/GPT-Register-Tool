"""Rust PyO3 unit `smsbower-phone-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.smsbower_phone

normalize_phone = _native.normalize_phone

__all__ = ['normalize_phone']
