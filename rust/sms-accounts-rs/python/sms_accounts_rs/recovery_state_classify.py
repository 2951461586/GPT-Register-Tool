"""Rust PyO3 unit `recovery-state-classify-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.recovery_state_classify

is_permanently_deactivated = _native.is_permanently_deactivated
_is_pre_otp_proxy_retryable = _native._is_pre_otp_proxy_retryable
_relogin_spent_email_code = _native._relogin_spent_email_code
_relogin_failure_shape = _native._relogin_failure_shape

__all__ = [
    "is_permanently_deactivated",
    "_is_pre_otp_proxy_retryable",
    "_relogin_spent_email_code",
    "_relogin_failure_shape",
]
