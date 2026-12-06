"""Rust PyO3 unit `normalize-proxy-url-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.normalize_proxy_url

normalize_proxy_url = _native.normalize_proxy_url
redact_proxy_url = _native.redact_proxy_url
strip_session_id = _native.strip_session_id
infer_proxy_country = _native.infer_proxy_country
_mask_credentials = _native._mask_credentials
redact_proxy_text = _native.redact_proxy_text
retarget_region = _native.retarget_region
infer_region = _native.infer_region
parse_proxy = _native.parse_proxy
parse_proxy_list = _native.parse_proxy_list
rotate_session = _native.rotate_session
normalize_proxy_url_batch = _native.normalize_proxy_url_batch
proxy_endpoints_batch = _native.proxy_endpoints_batch

__all__ = [
    'normalize_proxy_url',
    'redact_proxy_url',
    'strip_session_id',
    'infer_proxy_country',
    '_mask_credentials',
    'redact_proxy_text',
    'retarget_region',
    'infer_region',
    'parse_proxy',
    'parse_proxy_list',
    'rotate_session',
    'normalize_proxy_url_batch',
    'proxy_endpoints_batch',
]
