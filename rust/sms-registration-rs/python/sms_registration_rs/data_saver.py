"""Rust PyO3 unit `data-saver-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.data_saver

is_cacheable_static_asset = _native.is_cacheable_static_asset

__all__ = ['is_cacheable_static_asset']
