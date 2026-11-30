"""Rust PyO3 unit `account-promotion-url-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.account_promotion_url

coupon_url_for_campaign = _native.coupon_url_for_campaign

__all__ = ['coupon_url_for_campaign']
