"""Rust PyO3 unit `mail-otp-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.mail_otp

_extract_otp_from_text = _native._extract_otp_from_text
_looks_fake_otp_context = _native._looks_fake_otp_context
_message_looks_fake_otp_noise = _native._message_looks_fake_otp_noise
pick_latest_otp_candidate = _native.pick_latest_otp_candidate

__all__ = [
    '_extract_otp_from_text',
    '_looks_fake_otp_context',
    '_message_looks_fake_otp_noise',
    'pick_latest_otp_candidate',
]
