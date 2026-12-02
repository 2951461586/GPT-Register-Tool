"""Rust PyO3 unit `imap-rfc822-parse-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.imap_rfc822_parse

_decode_header_text = _native._decode_header_text
_select_imap_folders = _native._select_imap_folders
_parse_imap_rfc822 = _native._parse_imap_rfc822

__all__ = ['_decode_header_text', '_select_imap_folders', '_parse_imap_rfc822']
