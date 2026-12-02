"""Rust PyO3 unit `sanitize-text-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.sanitize_text

sanitize_text = _native.sanitize_text
sanitize_log_text = _native.sanitize_log_text
sanitize = _native.sanitize
sanitize_command_args = _native.sanitize_command_args

__all__ = ['sanitize_text', 'sanitize_log_text', 'sanitize', 'sanitize_command_args']
