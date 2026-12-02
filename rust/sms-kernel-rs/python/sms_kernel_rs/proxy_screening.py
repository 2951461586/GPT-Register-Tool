"""Rust PyO3 unit `proxy-screening-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.proxy_screening

classify_network_type = _native.classify_network_type
aggregate_by_asn = _native.aggregate_by_asn

__all__ = [
    'classify_network_type',
    'aggregate_by_asn',
]
