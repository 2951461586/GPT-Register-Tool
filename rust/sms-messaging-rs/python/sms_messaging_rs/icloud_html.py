"""Rust PyO3 unit `icloud-html-rs` inside `sms-messaging-rs`."""

from . import _native as _root_native

_native = _root_native.icloud_html

_strip_html_to_visible_text = _native._strip_html_to_visible_text
_latest_mail_received_at = _native._latest_mail_received_at
_decode_js_string = _native._decode_js_string
_with_message_limit = _native._with_message_limit
_same_origin = _native._same_origin
_extract_url_credentials = _native._extract_url_credentials
_yangyang_api_paths = _native._yangyang_api_paths
_parse_card_messages = _native._parse_card_messages
_parse_generic_html_messages = _native._parse_generic_html_messages

__all__ = [
    '_strip_html_to_visible_text',
    '_latest_mail_received_at',
    '_decode_js_string',
    '_with_message_limit',
    '_same_origin',
    '_extract_url_credentials',
    '_yangyang_api_paths',
    '_parse_card_messages',
    '_parse_generic_html_messages',
]
