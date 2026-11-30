"""Rust PyO3 unit `http-utils-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.http_utils

_is_allowed_callback_url = _native._is_allowed_callback_url
_minimal_chatgpt_cookie_header = _native._minimal_chatgpt_cookie_header

__all__ = ['_is_allowed_callback_url', '_minimal_chatgpt_cookie_header']
