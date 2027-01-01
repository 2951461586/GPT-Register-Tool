"""Rust PyO3 unit `upi-extract-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.upi_extract

_upi_collect_urls = _native._upi_collect_urls
_upi_scrape_page_identity = _native._upi_scrape_page_identity

__all__ = ['_upi_collect_urls', '_upi_scrape_page_identity']
