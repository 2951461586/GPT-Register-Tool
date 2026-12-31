"""Atomic JSON/text state files: the one owner of temp-file + ``os.replace``.

Seven modules wrote runtime ledgers with their own copy of this idiom (the
registration/remail/paypal proxy-health files, the phone probe cache, the phone
pool state, the UPI identity ledger and exit leases, the billing-address cursor,
the mailbox pool, the imported-session files and the config-usage counter), and
the copies disagreed where it mattered: some took the cross-process lock, some
only replaced atomically, and one built its temp name from the pid alone so two
threads of one process could collide on it.

The four runtime *proxy* files keep separate files on purpose (see
``docs/current/registration-and-proxy-architecture.md``) -- they key on disjoint
proxy sets and have different TTLs. What they share is this plumbing, which is
what lives here:

* :func:`atomic_write_text` -- unique temp file in the target directory, then
  ``os.replace``; optionally under :func:`cross_process_write_lock`.
* :func:`read_state_file` / :func:`write_state_file` -- the JSON pair.
* :func:`update_state_file` -- read-modify-write under one thread lock plus one
  cross-process lock, which is the only correct shape for a shared ledger.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .cross_process_gate import cross_process_write_lock

_THREAD_LOCKS: dict[str, threading.RLock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.RLock:
    """One re-entrant lock per path, so threads of one process serialise too.

    The OS byte lock is held per handle: taking it twice from the same process
    would only spin until the timeout instead of queueing. Callers that already
    hold this lock (``update_state_file``) can re-enter freely.
    """
    key = os.path.abspath(str(path))
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _THREAD_LOCKS[key] = lock
        return lock


def atomic_write_bytes(
    path: Path,
    payload: bytes,
    *,
    locked: bool = True,
    lock_timeout: float = 30.0,
) -> None:
    """Replace ``path`` with ``payload`` atomically.

    The temp file is unique per process, thread and call, so a concurrent writer
    can never observe or leave a half-written file. ``locked`` takes the
    cross-process write lock; pass ``False`` only when the caller already holds
    it for the whole read-modify-write.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp")
    try:
        temp.write_bytes(payload)
        if locked:
            with cross_process_write_lock(path.with_name(f"{path.name}.lock"), timeout=lock_timeout):
                os.replace(temp, path)
        else:
            os.replace(temp, path)
    except OSError:
        try:
            temp.unlink()
        except OSError:
            pass
        raise


def atomic_write_text(
    path: Path,
    text: str,
    *,
    locked: bool = True,
    encoding: str = "utf-8",
    lock_timeout: float = 30.0,
) -> None:
    """Replace ``path`` with ``text`` atomically (see :func:`atomic_write_bytes`)."""
    atomic_write_bytes(path, text.encode(encoding), locked=locked, lock_timeout=lock_timeout)


def read_state_file(path: Path) -> dict[str, Any]:
    """Return the parsed JSON object, or ``{}`` when it is absent or corrupt."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_state_file(
    path: Path,
    data: Mapping[str, Any],
    *,
    ensure_ascii: bool = True,
    indent: int | None = None,
    sort_keys: bool = False,
    compact: bool = False,
    locked: bool = True,
    lock_timeout: float = 30.0,
) -> None:
    """Serialise ``data`` and replace ``path`` atomically."""
    payload = json.dumps(
        data,
        ensure_ascii=ensure_ascii,
        indent=indent,
        sort_keys=sort_keys,
        separators=(",", ":") if compact else None,
    )
    atomic_write_text(path, payload, locked=locked, lock_timeout=lock_timeout)


def update_state_file(
    path: Path,
    mutate: Callable[[dict[str, Any]], Any],
    *,
    ensure_ascii: bool = True,
    indent: int | None = None,
    sort_keys: bool = False,
    compact: bool = False,
    lock_timeout: float = 30.0,
) -> dict[str, Any]:
    """Read-modify-write one JSON state file under both locks.

    ``mutate`` receives the current dict (``{}`` when absent or corrupt) and
    either mutates it in place or returns the replacement dict. The write happens
    under the same lock as the read, so two processes cannot lose each other's
    update.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _thread_lock(path), cross_process_write_lock(path.with_name(f"{path.name}.lock"), timeout=lock_timeout):
        data = read_state_file(path)
        result = mutate(data)
        if result is not None:
            data = result
        write_state_file(
            path,
            data,
            ensure_ascii=ensure_ascii,
            indent=indent,
            sort_keys=sort_keys,
            compact=compact,
            locked=False,
        )
        return data


__all__ = [
    "atomic_write_bytes",
    "atomic_write_text",
    "read_state_file",
    "update_state_file",
    "write_state_file",
]
