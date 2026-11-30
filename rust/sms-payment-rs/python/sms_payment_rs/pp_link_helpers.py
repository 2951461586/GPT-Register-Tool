"""Rust PyO3 unit `pp-link-helpers-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.pp_link_helpers

normalize_proxy_template = _native.normalize_proxy_template
proxy_for_country_template = _native.proxy_for_country_template
is_paypal_ba_approve_url = _native.is_paypal_ba_approve_url

__all__ = ['normalize_proxy_template', 'proxy_for_country_template', 'is_paypal_ba_approve_url']
