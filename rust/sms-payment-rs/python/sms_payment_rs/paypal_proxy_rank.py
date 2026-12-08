"""Rust PyO3 unit `paypal-proxy-rank-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.paypal_proxy_rank

rank_stage_proxies_json = _native.rank_stage_proxies_json

__all__ = ['rank_stage_proxies_json']
