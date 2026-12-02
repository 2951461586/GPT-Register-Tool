"""Rust PyO3 unit `proxy-health-rank-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.proxy_health_rank

proxy_health_key = _native.proxy_health_key
proxy_health_template_key = _native.proxy_health_template_key
rank_proxies = _native.rank_proxies

__all__ = ['proxy_health_key', 'proxy_health_template_key', 'rank_proxies']
