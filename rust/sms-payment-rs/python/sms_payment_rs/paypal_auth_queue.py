"""Rust PyO3 unit `paypal-auth-queue-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.paypal_auth_queue

_account_ref = _native._account_ref

__all__ = ['_account_ref']
