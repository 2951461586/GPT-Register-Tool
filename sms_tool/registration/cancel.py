"""Cooperative cancellation for CLI/desktop registration batches.

Three channels feed one in-process event:

* :func:`request_registration_cancel` -- programmatic producers (tests, future
  IPC commands).
* ``SIGINT``/``SIGBREAK`` handlers installed by :func:`cancel_scope` -- the
  first Ctrl+C requests a graceful stop, a second one hard-interrupts.
* :func:`start_stdin_cancel_listener` -- the desktop host writes ``cancel`` on
  the child's stdin when the operator confirms; inside a registration batch
  scope that raises the same cooperative flag, outside one (preflight, between
  rounds) it interrupts the main thread instead of hard-killing the process.

Workers observe the event at bounded checkpoints (between batch accounts,
between retry attempts, at registration stage boundaries, inside OTP polling,
before browser page operations). They stop with ``registration_cancelled``
results instead of dying mid-account, so persisted state and browser cleanup
stay consistent.
"""

from __future__ import annotations

import _thread
import contextlib
import signal
import sys
import threading
from collections.abc import Callable
from types import FrameType
from typing import Any


#: What ``signal.signal`` accepts and hands back: a callable, one of the
#: ``SIG_IGN``/``SIG_DFL``/``Handlers`` sentinels, or ``None``.  typeshed spells
#: this privately as ``signal._HANDLER``, so it is restated rather than imported.
#: Without it the install/restore pair below was typed ``object`` and the restore
#: call ``signal.signal(sig, previous)`` was the repo's last pyright error in the
#: registration tree (``reportArgumentType``, cancel.py:94).
SignalHandler = Callable[[int, FrameType | None], Any] | int | signal.Handlers | None


_cancel_event = threading.Event()
_scope_lock = threading.Lock()
_active_scopes = 0
_listener_lock = threading.Lock()
_listener_started = False


class RegistrationCancelled(Exception):
    """Raised at a cooperative checkpoint when cancellation was requested."""

    code = "registration_cancelled"

    def __str__(self) -> str:
        return self.code


def request_registration_cancel() -> None:
    _cancel_event.set()


def clear_registration_cancel() -> None:
    _cancel_event.clear()


def registration_cancel_requested() -> bool:
    return _cancel_event.is_set()


def ensure_not_cancelled() -> None:
    """Raise :class:`RegistrationCancelled` at a cooperative checkpoint."""
    if _cancel_event.is_set():
        raise RegistrationCancelled()


def cooperative_cancel_active() -> bool:
    """True while a :func:`cancel_scope` (batch execution) is installed."""
    with _scope_lock:
        return _active_scopes > 0


def _handle_host_cancel() -> None:
    """Stop cooperatively inside a batch scope; interrupt the main thread otherwise."""
    if cooperative_cancel_active():
        request_registration_cancel()
        return
    _thread.interrupt_main()


def start_stdin_cancel_listener(stream: Any = None) -> threading.Thread | None:
    """Read ``cancel`` lines from the host's stdin pipe (idempotent).

    Returns the listener thread, or ``None`` when stdin is unavailable or the
    listener was already started. Never raises: a closed pipe just ends it.
    """
    global _listener_started
    with _listener_lock:
        if _listener_started:
            return None
        _listener_started = True
    source = stream if stream is not None else getattr(sys, "stdin", None)
    if source is None:
        return None

    def _pump() -> None:
        try:
            for raw in source:
                if str(raw or "").strip().lower() == "cancel":
                    _handle_host_cancel()
        except (OSError, ValueError):
            return

    thread = threading.Thread(target=_pump, name="registration-cancel-listener", daemon=True)
    thread.start()
    return thread


def _install_cancel_signal_handlers() -> list[tuple[int, SignalHandler]]:
    def _handler(signum, frame):
        if not registration_cancel_requested():
            request_registration_cancel()
            print(
                "\n[!] Cancel requested; registration stops at the next safe checkpoint. "
                "Press Ctrl+C again to interrupt immediately.",
                flush=True,
            )
            return
        raise KeyboardInterrupt

    installed: list[tuple[int, SignalHandler]] = []
    signals = [signal.SIGINT]
    sigbreak = getattr(signal, "SIGBREAK", None)
    if sigbreak is not None:
        signals.append(sigbreak)
    for sig in signals:
        try:
            previous = signal.signal(sig, _handler)
        except (ValueError, OSError):
            # Not the main thread, or the platform refuses the handler.
            continue
        installed.append((sig, previous))
    return installed


@contextlib.contextmanager
def cancel_scope(*, install_signals: bool = True):
    """Own the global cancel flag for one batch run.

    On exit the signal handlers are restored and the flag is cleared, so a
    cancellation can never leak into a later batch in the same process.
    """
    global _active_scopes
    installed = _install_cancel_signal_handlers() if install_signals else []
    with _scope_lock:
        _active_scopes += 1
    try:
        yield
    finally:
        with _scope_lock:
            _active_scopes -= 1
            outermost = _active_scopes == 0
        for sig, previous in reversed(installed):
            try:
                signal.signal(sig, previous)
            except (ValueError, OSError):
                pass
        # A nested scope (command-level around a batch-level) must not clear the
        # flag its parent still owns; only the outermost exit does.
        if outermost:
            clear_registration_cancel()


def cancellable_sleep(seconds: float, *, poll_interval: float = 2.0, requested=None) -> bool:
    """Sleep ``seconds`` in bounded slices, aborting early on cancellation.

    ``requested`` is an extra predicate (e.g. a per-batch event) OR-ed with the
    global cancel flag. Returns True when cancellation was requested during the
    sleep (the caller should abort), False when the full duration elapsed.

    The budget is sliced up front and each slice is charged after its sleep
    returns, so the loop is finite even when ``time.sleep`` is faked to a no-op
    by tests or sandboxes.
    """
    import time

    def _stop() -> bool:
        if registration_cancel_requested():
            return True
        return bool(requested()) if requested is not None else False

    total = max(0.0, float(seconds or 0.0))
    if total <= 0:
        return _stop()
    step = max(0.05, min(float(poll_interval or 2.0), total))
    slept = 0.0
    while slept < total:
        if _stop():
            return True
        slice_seconds = min(step, total - slept)
        time.sleep(slice_seconds)
        slept += slice_seconds
    return _stop()


__all__ = [
    "RegistrationCancelled",
    "cancellable_sleep",
    "cancel_scope",
    "clear_registration_cancel",
    "cooperative_cancel_active",
    "ensure_not_cancelled",
    "registration_cancel_requested",
    "request_registration_cancel",
    "start_stdin_cancel_listener",
]
