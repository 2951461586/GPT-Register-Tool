"""Rust PyO3 unit `proxy-routing-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.proxy_routing

parse_lane_proxy_pool = _native.parse_lane_proxy_pool
canonical_lane_pool = _native.canonical_lane_pool
canonical_payment_pools = _native.canonical_payment_pools
proxy_pool_for = _native.proxy_pool_for
proxy_affinity = _native.proxy_affinity
_endpoint_matches = _native._endpoint_matches
legacy_mailbox_proxy_candidates = _native.legacy_mailbox_proxy_candidates

__all__ = [
    'parse_lane_proxy_pool',
    'canonical_lane_pool',
    'canonical_payment_pools',
    'proxy_pool_for',
    'proxy_affinity',
    '_endpoint_matches',
    'legacy_mailbox_proxy_candidates',
]
