"""Rust PyO3 unit `sentinel-device-check-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.sentinel_device_check

_validate_sentinel_device_payload = _native._validate_sentinel_device_payload

__all__ = ['_validate_sentinel_device_payload']
