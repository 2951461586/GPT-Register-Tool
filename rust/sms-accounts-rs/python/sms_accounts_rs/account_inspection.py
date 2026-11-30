"""Rust PyO3 unit `account-inspection-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.account_inspection

decode_jwt_exp = _native.decode_jwt_exp

__all__ = ['decode_jwt_exp']
