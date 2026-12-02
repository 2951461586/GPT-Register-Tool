"""Terminal account-state vocabulary and retry-guard dead-end reader (Layer-5 single owner).

Lives in ``sms_tool/kernel/`` so ``accounts/``, ``desktop/read``, and Layer-5
``proxy/`` (``edge_probe``) can inspect terminal/partial registration states
without lateral or upward imports across ``accounts`` or ``registration``.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .cross_process_gate import cross_process_write_lock
from .native_loader import load_native_module
from .paths import runtime_file

_RETRY_GUARD_LOCK = threading.Lock()
PARTIAL_REGISTERED = "partial_registered"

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


def mailbox_registration_status(record: Mapping[str, Any] | None, *, known_partial: bool = False) -> str:
    """Classify a mailbox pool row's registration status without importing ``registration/``."""
    row = record or {}
    status = str(row.get("status") or "").strip().casefold()
    if status == "registered":
        return "registered"
    if known_partial or status == PARTIAL_REGISTERED or row.get("registration_state") == PARTIAL_REGISTERED:
        return PARTIAL_REGISTERED
    return "unknown"


def read_retry_guard_dead_end_emails(
    config: Mapping[str, Any] | None = None,
    *,
    path: Path | None = None,
) -> set[str]:
    """Read permanent dead-end addresses from ``registration_retry_guard.json`` in one locked pass."""
    guard_path = path or runtime_file(config or {}, "registration_retry_guard.json")
    with _RETRY_GUARD_LOCK, cross_process_write_lock(guard_path.with_suffix(".lock"), timeout=10):
        try:
            raw = json.loads(guard_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return set()
    if not isinstance(raw, dict):
        return set()
    return {str(key).strip().casefold() for key, row in raw.items() if isinstance(row, Mapping) and row.get("dead_end")}


__all__ = [
    "ACCOUNT_DEACTIVATED_MARKERS",
    "PARTIAL_REGISTERED",
    "TERMINAL_ACCOUNT_STATUSES",
    "is_terminal_account_status",
    "mailbox_registration_status",
    "read_retry_guard_dead_end_emails",
    "text_has_account_deactivated",
]
