"""Terminal account-state vocabulary and retry-guard dead-end reader (Layer-5 single owner).

Lives in ``sms_tool/kernel/`` so ``accounts/``, ``desktop/read``, and Layer-5
``proxy/`` (``edge_probe``) can inspect terminal/partial registration states
without lateral or upward imports across ``accounts`` or ``registration``.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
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


_SQLITE_MAGIC = b"SQLite format 3\x00"


def _is_sqlite_file(path: Path) -> bool:
    try:
        with path.open("rb") as handle:
            header = handle.read(16)
    except OSError:
        return False
    return header == _SQLITE_MAGIC


def _dead_ends_from_json_file(guard_path: Path) -> set[str]:
    try:
        raw = json.loads(guard_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return set()
    if not isinstance(raw, dict):
        return set()
    return {str(key).strip().casefold() for key, row in raw.items() if isinstance(row, Mapping) and row.get("dead_end")}


def _dead_ends_from_sqlite_file(guard_path: Path) -> tuple[set[str], bool]:
    try:
        with contextlib.closing(sqlite3.connect(str(guard_path), timeout=10.0)) as conn:
            rows = conn.execute("SELECT email FROM registration_retry_guard WHERE dead_end = 1").fetchall()
            meta = conn.execute("SELECT value FROM retry_guard_meta WHERE key = 'legacy_json_imported'").fetchone()
        imported = bool(meta and str(meta[0]) == "1")
        return {str(row[0]).strip().casefold() for row in rows if row and row[0]}, imported
    except sqlite3.Error:
        return set(), True


def read_retry_guard_dead_end_emails(
    config: Mapping[str, Any] | None = None,
    *,
    path: Path | None = None,
) -> set[str]:
    """Read permanent dead-end addresses from the retry-guard SQLite WAL store (with legacy JSON fallback)."""
    if path is not None:
        with _RETRY_GUARD_LOCK, cross_process_write_lock(path.with_suffix(".lock"), timeout=10):
            if not path.is_file():
                return set()
            if path.suffix.lower() != ".json" and _is_sqlite_file(path):
                emails, _ = _dead_ends_from_sqlite_file(path)
                return emails
            return _dead_ends_from_json_file(path)

    cfg = config or {}
    sqlite_path = runtime_file(cfg, "registration_retry_guard.sqlite3")
    json_path = runtime_file(cfg, "registration_retry_guard.json")
    if sqlite_path.is_file():
        with _RETRY_GUARD_LOCK, cross_process_write_lock(sqlite_path.with_suffix(".lock"), timeout=10):
            if _is_sqlite_file(sqlite_path):
                emails, imported = _dead_ends_from_sqlite_file(sqlite_path)
                if not imported and json_path.is_file():
                    emails |= _dead_ends_from_json_file(json_path)
                return emails
            return _dead_ends_from_json_file(sqlite_path)
    if not json_path.is_file():
        return set()
    with _RETRY_GUARD_LOCK, cross_process_write_lock(json_path.with_suffix(".lock"), timeout=10):
        return _dead_ends_from_json_file(json_path)


__all__ = [
    "ACCOUNT_DEACTIVATED_MARKERS",
    "PARTIAL_REGISTERED",
    "TERMINAL_ACCOUNT_STATUSES",
    "is_terminal_account_status",
    "mailbox_registration_status",
    "read_retry_guard_dead_end_emails",
    "text_has_account_deactivated",
]
