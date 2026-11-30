"""Rust PyO3 unit `codex-oauth-stage-rs` inside `sms-accounts-rs`."""

from . import _native as _root_native

_native = _root_native.codex_oauth_stage

_detect_protocol_stage = _native._detect_protocol_stage

__all__ = ['_detect_protocol_stage']
