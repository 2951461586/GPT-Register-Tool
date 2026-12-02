"""Terminal account-state vocabulary (Layer-5 single owner).

Lives in ``sms_tool/kernel/`` so both ``accounts/`` and Layer-5 ``proxy/``
(``edge_probe``) can inspect deactivation markers without a downward/lateral
import from ``proxy`` into ``accounts``.
"""

from __future__ import annotations

from typing import Any

from .native_loader import load_native_module

_NATIVE_ACCOUNT_TERMINAL = load_native_module(
    "sms-accounts-rs", "sms_accounts_rs.account_terminal", "RUST_ANYTHING_UNIT_ACCOUNT_TERMINAL"
)
_NATIVE_TEXT_HAS_ACCOUNT_DEACTIVATED = (
    getattr(_NATIVE_ACCOUNT_TERMINAL, "text_has_account_deactivated", None)
    if _NATIVE_ACCOUNT_TERMINAL is not None
    else None
)
_UNSET = object()

TERMINAL_ACCOUNT_STATUSES = frozenset(
    {
        "account_deactivated",
        "deactivated",
        "dropped",
        "token_revoked",
    }
)

ACCOUNT_DEACTIVATED_MARKERS = (
    "account_deactivated",
    "account_deatived",  # historic typo variant that really occurred upstream
    "deleted or deactivated",
    "account has been deleted",
    "account has been deactivated",
)


def is_terminal_account_status(status: Any) -> bool:
    """True when ``status`` is an explicit terminal account status."""
    return str(status or "").strip().lower() in TERMINAL_ACCOUNT_STATUSES


def text_has_account_deactivated(text: Any, *, _native_fn: Any = _UNSET) -> bool:
    """True when free text carries a deactivation marker."""
    native_fn = _NATIVE_TEXT_HAS_ACCOUNT_DEACTIVATED if _native_fn is _UNSET else _native_fn
    if native_fn is not None and (text is None or isinstance(text, str)):
        return native_fn(text)
    lowered = str(text or "").lower()
    return any(marker in lowered for marker in ACCOUNT_DEACTIVATED_MARKERS)


__all__ = [
    "ACCOUNT_DEACTIVATED_MARKERS",
    "TERMINAL_ACCOUNT_STATUSES",
    "is_terminal_account_status",
    "text_has_account_deactivated",
]
