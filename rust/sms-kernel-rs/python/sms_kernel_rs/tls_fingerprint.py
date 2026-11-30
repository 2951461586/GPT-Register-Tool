"""Rust PyO3 unit `tls-fingerprint-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.tls_fingerprint

permute_extension_order = _native.permute_extension_order

__all__ = ['permute_extension_order']
