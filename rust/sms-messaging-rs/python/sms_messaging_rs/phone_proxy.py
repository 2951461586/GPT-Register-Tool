"""Rust PyO3 unit `phone-proxy-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.phone_proxy

_api_url_for_region = _native._api_url_for_region

__all__ = ['_api_url_for_region']
