"""Rust PyO3 unit `browser-flow-recovery-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.browser_flow_recovery

is_navigation_retryable = _native.is_navigation_retryable

__all__ = ['is_navigation_retryable']
