"""Rust PyO3 unit `registration-quality-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.registration_quality

_aggregate_progress_jsonl = _native._aggregate_progress_jsonl

__all__ = ['_aggregate_progress_jsonl']
