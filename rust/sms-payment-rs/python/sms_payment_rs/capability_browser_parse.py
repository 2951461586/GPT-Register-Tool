"""Rust PyO3 unit `capability-browser-parse-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.capability_browser_parse

_playwright_proxy = _native._playwright_proxy

__all__ = ['_playwright_proxy']
