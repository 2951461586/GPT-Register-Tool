"""Rust PyO3 unit `playwright-proxy-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.playwright_proxy

_playwright_proxy = _native._playwright_proxy

__all__ = ['_playwright_proxy']
