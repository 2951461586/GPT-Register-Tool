"""Rust PyO3 unit `mailbox-parsers-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.mailbox_parsers

_parse_mailbox_pool_text = _native._parse_mailbox_pool_text
_parse_mailbox_password_text = _native._parse_mailbox_password_text

__all__ = ['_parse_mailbox_pool_text', '_parse_mailbox_password_text']
