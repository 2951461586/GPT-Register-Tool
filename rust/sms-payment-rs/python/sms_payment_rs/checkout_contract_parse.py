"""Rust PyO3 unit `checkout-contract-parse-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.checkout_contract_parse

extract_stripe_capability_evidence = _native.extract_stripe_capability_evidence

__all__ = ['extract_stripe_capability_evidence']
