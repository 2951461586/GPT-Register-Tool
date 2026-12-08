"""Terminal account-state vocabulary (accounts compatibility facade).

Canonical definitions live in ``sms_tool.kernel.account_terminal`` so Layer-5
``proxy/edge_probe`` can inspect deactivation markers without importing
``sms_tool.accounts``. This module re-exports the vocabulary and keeps the
``_NATIVE_TEXT_HAS_ACCOUNT_DEACTIVATED`` patch seam intact for parity tests.
"""

from __future__ import annotations

from typing import Any

from ..kernel.account_terminal import (
    ACCOUNT_DEACTIVATED_MARKERS as ACCOUNT_DEACTIVATED_MARKERS,
    TERMINAL_ACCOUNT_STATUSES as TERMINAL_ACCOUNT_STATUSES,
    _NATIVE_ACCOUNT_TERMINAL as _NATIVE_ACCOUNT_TERMINAL,
    _NATIVE_TEXT_HAS_ACCOUNT_DEACTIVATED as _NATIVE_TEXT_HAS_ACCOUNT_DEACTIVATED,
    is_terminal_account_status as is_terminal_account_status,
    load_native_module as load_native_module,
    text_has_account_deactivated as _kernel_text_has_account_deactivated,
)


def text_has_account_deactivated(text: Any) -> bool:
    """True when free text carries a deactivation marker."""
    return _kernel_text_has_account_deactivated(text, _native_fn=_NATIVE_TEXT_HAS_ACCOUNT_DEACTIVATED)


__all__ = [
    "ACCOUNT_DEACTIVATED_MARKERS",
    "TERMINAL_ACCOUNT_STATUSES",
    "is_terminal_account_status",
    "text_has_account_deactivated",
]
