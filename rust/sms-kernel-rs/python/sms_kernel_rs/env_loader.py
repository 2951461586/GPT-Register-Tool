"""Rust PyO3 unit `env-loader-rs` inside `sms-kernel-rs`."""

from . import _native as _root_native

_native = _root_native.env_loader

_parse_lines = _native._parse_lines

__all__ = ['_parse_lines']
