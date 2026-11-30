"""Rust PyO3 unit `registration-device-seed-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.registration_device_seed

_derive_seeded_device_ids = _native._derive_seeded_device_ids

__all__ = ['_derive_seeded_device_ids']
