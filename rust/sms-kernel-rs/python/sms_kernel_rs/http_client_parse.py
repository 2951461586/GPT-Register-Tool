"""Rust PyO3 unit `http-client-parse-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.http_client_parse

is_transient_transport_error = _native.is_transient_transport_error

__all__ = ['is_transient_transport_error']
