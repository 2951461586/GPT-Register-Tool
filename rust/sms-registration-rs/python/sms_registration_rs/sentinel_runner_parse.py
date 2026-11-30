"""Rust PyO3 unit `sentinel-runner-parse-rs` inside `sms-registration-rs`."""

from . import _native as _root_native

_native = _root_native.sentinel_runner_parse

_impersonate_version = _native._impersonate_version

__all__ = ['_impersonate_version']
