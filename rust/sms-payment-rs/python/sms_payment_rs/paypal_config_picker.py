"""Rust PyO3 unit `paypal-config-picker-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.paypal_config_picker

_safe_paypal_session_stem = _native._safe_paypal_session_stem

__all__ = ['_safe_paypal_session_stem']
