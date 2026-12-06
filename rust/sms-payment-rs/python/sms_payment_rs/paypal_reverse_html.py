"""Rust PyO3 unit `paypal-reverse-html-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.paypal_reverse_html

extract_hidden_fields = _native.extract_hidden_fields
extract_input_fields = _native.extract_input_fields
extract_select_fields = _native.extract_select_fields
find_form_by_fields = _native.find_form_by_fields
find_signup_form = _native.find_signup_form
find_submit_form = _native.find_submit_form
extract_challenge_form = _native.extract_challenge_form

__all__ = [
    'extract_hidden_fields',
    'extract_input_fields',
    'extract_select_fields',
    'find_form_by_fields',
    'find_signup_form',
    'find_submit_form',
    'extract_challenge_form',
]
