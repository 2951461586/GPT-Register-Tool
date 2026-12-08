"""Rust PyO3 unit `auth-headers-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.auth_headers

_browser_version = _native._browser_version
_full_version_list = _native._full_version_list
accept_encoding_for = _native.accept_encoding_for
origin_from_referer = _native.origin_from_referer
_extract_chatgpt_client_version = _native._extract_chatgpt_client_version
validate_protocol_fingerprint = _native.validate_protocol_fingerprint

__all__ = [
    "_browser_version",
    "_full_version_list",
    "accept_encoding_for",
    "origin_from_referer",
    "_extract_chatgpt_client_version",
    "validate_protocol_fingerprint",
]
