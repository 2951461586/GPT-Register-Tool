"""Rust PyO3 unit `qualification-parse-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.qualification_parse

parse_method_selection = _native.parse_method_selection

__all__ = ['parse_method_selection']
