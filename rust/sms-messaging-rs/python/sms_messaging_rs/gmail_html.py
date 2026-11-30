"""Rust PyO3 unit `gmail-html-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.gmail_html

_html_to_text = _native._html_to_text
_parse_proxy_url = _native._parse_proxy_url

__all__ = ['_html_to_text', '_parse_proxy_url']
