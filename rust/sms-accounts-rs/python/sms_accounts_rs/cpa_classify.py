"""Rust PyO3 unit `cpa-classify-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.cpa_classify

classify_cpa_auth_file = _native.classify_cpa_auth_file

__all__ = ['classify_cpa_auth_file']
