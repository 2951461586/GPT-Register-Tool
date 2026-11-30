"""Rust PyO3 unit `wham-usage-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.wham_usage

parse_wham_usage = _native.parse_wham_usage

__all__ = ['parse_wham_usage']
