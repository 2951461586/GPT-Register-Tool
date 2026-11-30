"""Rust PyO3 unit `extract-server-parse-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.extract_server_parse

_validate_api_base = _native._validate_api_base

__all__ = ['_validate_api_base']
