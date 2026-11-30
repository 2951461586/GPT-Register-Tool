"""Rust PyO3 unit `sentinel-tokens-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.sentinel_tokens

_solve_pow = _native._solve_pow

__all__ = ['_solve_pow']
