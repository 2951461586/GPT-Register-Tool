"""Rust PyO3 unit `browser-flow-decisions-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.browser_flow_decisions

needs_chat_base_navigation = _native.needs_chat_base_navigation

__all__ = ['needs_chat_base_navigation']
