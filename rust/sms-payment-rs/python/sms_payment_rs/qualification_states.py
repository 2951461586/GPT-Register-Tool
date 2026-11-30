"""Rust PyO3 unit `qualification-states-rs` inside `sms-payment-rs`."""

from . import _native as _root_native

_native = _root_native.qualification_states

qualification_state = _native.qualification_state
qualification_label = _native.qualification_label

__all__ = ['qualification_state', 'qualification_label']
