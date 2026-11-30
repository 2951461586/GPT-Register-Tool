"""Rust PyO3 unit `operation-journal-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.operation_journal

_hash_public_operation_id = _native._hash_public_operation_id

__all__ = ['_hash_public_operation_id']
