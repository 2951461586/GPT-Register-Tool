"""Rust PyO3 unit `sentinel-client-digest-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.sentinel_client_digest

_secret_digest = _native._secret_digest

__all__ = ['_secret_digest']
