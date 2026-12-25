"""Cross-process counting semaphore backed by OS file locks.

``registration_concurrency`` stage gates and the ``sentinel_tokens`` admission
gate are in-process ``BoundedSemaphore`` objects, so running the CLI and the
desktop workbench (or two CLIs) at the same time oversells the proxy/sentinel
quota each gate is meant to enforce.  This module provides a slot-file
semaphore: acquiring takes an exclusive OS lock on one of ``limit`` slot files
under ``runtime/gates/<name>/``, so the cap holds across every process on the
machine.  The probe cache pattern (atomic temp + replace) is not needed here
because the lock itself lives in the filesystem.
"""

from __future__ import annotations

import contextlib
import os
import threading
import time
from pathlib import Path

try:  # Windows
    import msvcrt

    def _lock_byte(handle) -> None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_byte(handle) -> None:
        try:
            os.lseek(handle.fileno(), 0, os.SEEK_SET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
except ImportError:  # POSIX fallback
    import fcntl

    # ``pyrightconfig.json`` pins ``pythonPlatform: Windows``, so this branch is
    # unreachable for the checker and it has no ``fcntl`` stubs: the module and its
    # POSIX-only attributes are invisible to it. The runtime shape is correct
    # (``fcntl.flock`` exists wherever this branch is taken), so the suppression is
    # at the two call sites rather than a loosening of the checker.
    def _lock_byte(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # pyright: ignore[reportAttributeAccessIssue]

    def _unlock_byte(handle) -> None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)  # pyright: ignore[reportAttributeAccessIssue]
        except OSError:
            pass


class GateTimeoutError(TimeoutError):
    """Raised when a slot cannot be acquired within the timeout."""


class CrossProcessSemaphore:
    """Counting semaphore shared by every process using the same gate directory."""

    def __init__(self, name: str, limit: int, *, base_dir: str | Path) -> None:
        self.name = str(name or "gate").strip() or "gate"
        self.limit = max(1, int(limit))
        self.gate_dir = Path(base_dir) / "gates" / _safe_name(self.name)
        self.gate_dir.mkdir(parents=True, exist_ok=True)
        self._local_lock = threading.RLock()
        self._handles: list = []
        self._ctx_local = threading.local()

    def _slot_path(self, slot: int) -> Path:
        return self.gate_dir / f"slot-{slot}.lock"

    def acquire(self, timeout: float = 600.0, *, poll_interval: float = 0.1):
        """Block until a slot is free, up to ``timeout`` seconds, and return its handle.

        Callers sharing one instance across threads must pass this exact handle
        back to ``release(handle)`` so one thread never unlocks another's slot.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        while True:
            with self._local_lock:
                if len(self._handles) >= self.limit:
                    pass  # this process already holds every slot
                else:
                    handle = self._try_acquire_any_slot()
                    if handle is not None:
                        self._handles.append(handle)
                        return handle
            if time.monotonic() >= deadline:
                raise GateTimeoutError(f"cross-process gate '{self.name}' did not free a slot within {timeout}s")
            time.sleep(poll_interval)

    def _try_acquire_any_slot(self):
        for slot in range(self.limit):
            path = self._slot_path(slot)
            try:
                handle = open(path, "ab+")
            except OSError:
                # The gate directory can disappear underneath a waiter: the
                # owner calls ``discard()`` after releasing.  Without this
                # re-create the waiter would poll forever against a gate that
                # nobody holds any more.
                try:
                    self.gate_dir.mkdir(parents=True, exist_ok=True)
                except OSError:
                    continue
                try:
                    handle = open(path, "ab+")
                except OSError:
                    continue
            try:
                _lock_byte(handle)
            except OSError:
                handle.close()
                continue
            return handle
        return None

    def release(self, handle=None) -> None:
        with self._local_lock:
            if handle is None:
                if not self._handles:
                    return
                handle = self._handles.pop()
            else:
                try:
                    self._handles.remove(handle)
                except ValueError:
                    # Not held by this gate (or already released): never touch
                    # another holder's file handle.
                    return
            try:
                _unlock_byte(handle)
            finally:
                handle.close()

    def discard(self) -> None:
        """Best-effort removal of this gate's slot files and its directory.

        Only valid for **ephemeral** gates -- ones whose ``name`` is unique per
        operation and will never be meaningfully acquired again once the owner
        has released it (``payment-batch-<batch_id>``,
        ``payment-operation-<key_hash>``).  Those names are unbounded, so every
        run would otherwise leave behind a permanent empty file plus an empty
        directory; at the time of writing 3,949 batch gates and 806 operation
        gates had accumulated that way.

        Never call this on a **reused** gate such as ``registration_<stage>``.
        A reused gate is created once and acquired by unrelated processes for
        the lifetime of the machine; deleting its directory while another
        process still holds the old inode lets a newcomer create a *fresh* slot
        file and lock it, so two processes end up holding the same slot.  That
        is why the call sites are enumerated by
        ``tests/config/test_cross_process_gate.py`` instead of being left to habit.

        Removal is best-effort on purpose: if any process still holds an open
        handle on a slot file the OS refuses the unlink (Windows) or unlinks
        the name while the inode survives (POSIX).  Either way the leftover is
        an empty file that the operator-facing retention CLI retires later, and
        the correctness of the gate never depends on this succeeding.  (Do not
        name that script here: a test asserts no module under ``sms_tool/`` even
        mentions it, so the retention tool can never ride a hot path.)

        Safe to call more than once, and safe to call without acquiring.
        """
        for slot in range(self.limit):
            with contextlib.suppress(OSError):
                self._slot_path(slot).unlink()
        with contextlib.suppress(OSError):
            self.gate_dir.rmdir()

    def __enter__(self) -> "CrossProcessSemaphore":
        handle = self.acquire()
        stack = getattr(self._ctx_local, "stack", None)
        if stack is None:
            stack = self._ctx_local.stack = []
        stack.append(handle)
        return self

    def __exit__(self, *exc_info) -> None:
        stack = getattr(self._ctx_local, "stack", None)
        self.release(stack.pop() if stack else None)


def _safe_name(name: str) -> str:
    return "".join(char if char.isalnum() or char in "-_." else "_" for char in name)


@contextlib.contextmanager
def cross_process_write_lock(lock_path: str | Path, *, timeout: float = 30.0, poll_interval: float = 0.05):
    """Exclusive cross-process lock for serialising writes to a shared file.

    Reuses the same OS byte-lock primitive as ``CrossProcessSemaphore`` so two
    backend processes (CLI + workbench, or two CLIs) cannot interleave writes to
    the same state file and hand out the same phone number / proxy slot twice.
    Blocks up to ``timeout`` seconds; raises ``GateTimeoutError`` if it cannot
    acquire the lock in time (never silently proceeds with a torn write).
    """
    lock_path = Path(lock_path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "ab+")
    except OSError as exc:
        # GateTimeoutError subclasses OSError, so existing ``except OSError``
        # callers still catch lock-file creation/open failures.
        raise GateTimeoutError(
            f"cross-process write lock {lock_path} file cannot be opened ({type(exc).__name__})"
        ) from exc
    deadline = time.monotonic() + max(0.0, float(timeout))
    acquired = False
    try:
        while True:
            try:
                _lock_byte(handle)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise GateTimeoutError(f"cross-process write lock {lock_path} not acquired within {timeout}s")
                time.sleep(poll_interval)
        yield
    finally:
        if acquired:
            _unlock_byte(handle)
        try:
            handle.close()
        except OSError:
            pass
