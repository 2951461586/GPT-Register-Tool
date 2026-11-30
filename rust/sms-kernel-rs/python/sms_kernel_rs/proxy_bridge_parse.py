"""Rust PyO3 unit `proxy-bridge-parse-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.proxy_bridge_parse

_addr_type = _native._addr_type
_host_matches_blocked = _native._host_matches_blocked

__all__ = ['_addr_type', '_host_matches_blocked']
