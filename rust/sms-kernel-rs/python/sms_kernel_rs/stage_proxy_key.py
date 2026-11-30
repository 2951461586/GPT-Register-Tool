"""Rust PyO3 unit `stage-proxy-key-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.stage_proxy_key

proxy_key = _native.proxy_key

__all__ = ['proxy_key']
