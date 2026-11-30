"""Rust PyO3 unit `browser-flow-session-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.browser_flow_session

_browser_failure_class = _native._browser_failure_class

__all__ = ['_browser_failure_class']
