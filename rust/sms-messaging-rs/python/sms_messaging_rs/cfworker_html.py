"""Rust PyO3 unit `cfworker-html-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.cfworker_html

_strip_leading_css = _native._strip_leading_css
_display_text = _native._display_text
_extract_emails = _native._extract_emails
_decode_rfc822_body = _native._decode_rfc822_body
_normalize_cfworker_messages = _native._normalize_cfworker_messages
_emails_from_value = _native._emails_from_value
_message_recipients = _native._message_recipients

__all__ = [
    '_strip_leading_css',
    '_display_text',
    '_extract_emails',
    '_decode_rfc822_body',
    '_normalize_cfworker_messages',
    '_emails_from_value',
    '_message_recipients',
]
