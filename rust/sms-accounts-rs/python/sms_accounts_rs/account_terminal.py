"""Rust PyO3 unit `account-terminal-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.account_terminal

text_has_account_deactivated = _native.text_has_account_deactivated

__all__ = ['text_has_account_deactivated']
