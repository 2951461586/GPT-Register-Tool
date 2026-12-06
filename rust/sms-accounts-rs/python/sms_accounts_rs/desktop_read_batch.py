"""Rust PyO3 unit `desktop-read-batch-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.desktop_read_batch

_sanitize_raw_json_batch = _native._sanitize_raw_json_batch
_batch_read_session_file_states = _native._batch_read_session_file_states
_parse_mailbox_pool_text = _native._parse_mailbox_pool_text
_access_token_probe_status_code = _native._access_token_probe_status_code
_extract_desktop_row_bundle_batch = _native._extract_desktop_row_bundle_batch

__all__ = [
    '_sanitize_raw_json_batch',
    '_batch_read_session_file_states',
    '_parse_mailbox_pool_text',
    '_access_token_probe_status_code',
    '_extract_desktop_row_bundle_batch',
]
