"""Rust PyO3 unit `paypal-dom-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.paypal_dom

_value_matches = _native._value_matches

__all__ = ['_value_matches']
