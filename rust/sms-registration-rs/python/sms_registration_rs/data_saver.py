"""Rust PyO3 unit `data-saver-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.data_saver

is_cacheable_static_asset = _native.is_cacheable_static_asset
should_abort_request = _native.should_abort_request
classify_request = _native.classify_request

__all__ = ['is_cacheable_static_asset', 'should_abort_request', 'classify_request']
