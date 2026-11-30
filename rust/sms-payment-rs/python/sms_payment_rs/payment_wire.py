"""Rust PyO3 unit `payment-wire-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.payment_wire

extract_web_deployment_attestation = _native.extract_web_deployment_attestation
_compact_diagnostic = _native._compact_diagnostic

__all__ = ['extract_web_deployment_attestation', '_compact_diagnostic']
