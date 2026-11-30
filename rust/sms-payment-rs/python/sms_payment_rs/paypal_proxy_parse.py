"""Rust PyO3 unit `paypal-proxy-parse-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.paypal_proxy_parse

is_retryable_network_error = _native.is_retryable_network_error
_proxy_scheme_candidates = _native._proxy_scheme_candidates

__all__ = ['is_retryable_network_error', '_proxy_scheme_candidates']
