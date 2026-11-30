"""Rust PyO3 unit `error-classification-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.error_classification

classify_error = _native.classify_error
is_terminal_registration_error = _native.is_terminal_registration_error

__all__ = ['classify_error', 'is_terminal_registration_error']
