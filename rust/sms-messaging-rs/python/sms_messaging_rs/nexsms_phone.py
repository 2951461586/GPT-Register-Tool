"""Rust PyO3 unit `nexsms-phone-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.nexsms_phone

api_phone_number = _native.api_phone_number

__all__ = ['api_phone_number']
