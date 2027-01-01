"""Concurrency gates for expensive registration stage groups.

Registration progress reporting remains independent. This module owns only
stage-to-resource mapping, bounded admission, gate lifetime, and aggregate wait
metrics.

Admission is layered: an in-process ``BoundedSemaphore`` keeps local fairness
and existing single-process behaviour, and (by default) a cross-process
file-lock semaphore enforces the same cap across every process on the machine,
so running the CLI and the desktop workbench concurrently no longer oversells
the proxy/sentinel quota a group is meant to bound. Disable the outer layer
with ``registration.stage_concurrency.cross_process: false``.

Ownership is **explicit**: :func:`acquire_registration_stage` returns a
:class:`RegistrationStageLease` that the caller owns and must release. It is
deliberately *not* tracked in a :class:`contextvars.ContextVar`. Worker threads
of a ``ThreadPoolExecutor`` are reused and ``submit()`` does not copy the
context, so a context-local "which gate do I own" marker leaks into the next
task on the same worker; that task then believes it already holds the group and
skips acquisition, silently disabling the cap. See
``tests/registration/test_registration_stage_concurrency.py`` for the regression guard.
"""

from __future__ import annotations

import copy
import logging
import threading
import time
from typing import Any

from ..config import CFG
from ..kernel.cross_process_gate import CrossProcessSemaphore, GateTimeoutError
from ..kernel.paths import runtime_file
from .flags import coerce_flag


_LOGGER = logging.getLogger(__name__)


_STAGE_GROUPS = {
    "browser_slot": "browser_slot",
    "auth_flow": "auth",
    "user_register": "network",
    "email_otp_send": "network",
    "email_otp_resend": "network",
    "email_otp_validate": "network",
    "create_account": "network",
    "auth_session": "network",
    "codex_oauth": "network",
    "access_token_probe": "at_probe",
    "payment_link": "payment",
}
_DEFAULT_CAPS = {"browser_slot": 4, "auth": 1, "network": 4, "at_probe": 4, "payment": 2}
_CROSS_GATE_TIMEOUT_SECONDS = 600.0
_LOCAL_GATE_TIMEOUT_SECONDS = 600.0
#: How long a failed cross-process gate stays remembered before it is retried.
#:
#: The failure used to be cached as ``None`` for the rest of the process, which
#: silently dropped the cross-process half of the cap (CLI + desktop running at
#: once) after one transient lock-directory error.  Reusing the failure for a
#: short window keeps a broken environment from paying a failed lock creation on
#: every stage transition, without turning a transient error permanent.
_CROSS_GATE_RETRY_SECONDS = 30.0

_gate_lock = threading.Lock()
_stage_gates: dict[tuple[str, int], threading.BoundedSemaphore] = {}
_cross_gates: dict[tuple[str, int], CrossProcessSemaphore | None] = {}
_cross_gate_retry_at: dict[tuple[str, int], float] = {}
_metrics_lock = threading.Lock()
_metrics: dict[str, dict[str, float]] = {}
# Rate-limit cooldown state lives in ``transport.backoff`` so ``auth_flow.deps``
# can share it without importing ``registration`` (process-wide on purpose: an
# HTTP 429 throttles the egress IP shared by every account in the process).


class RegistrationStageLease:
    """Explicit ownership of one held stage gate.

    The holder is responsible for :meth:`release`. Releasing twice is a no-op,
    and releasing a gate whose permit was already returned by someone else is
    recorded in the stage metrics instead of being silently swallowed, because
    an over-release means the cap has been corrupted for the rest of the
    process lifetime.
    """

    __slots__ = ("group", "waited_ms", "_gate", "_cross", "_cross_handle", "_released")

    def __init__(
        self,
        group: str,
        gate: threading.BoundedSemaphore,
        cross: CrossProcessSemaphore | None,
        waited_ms: float,
        cross_handle: Any = None,
    ) -> None:
        self.group = group
        self.waited_ms = waited_ms
        self._gate = gate
        self._cross = cross
        self._cross_handle = cross_handle
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._cross is not None:
            try:
                self._cross.release(self._cross_handle)
            except OSError:
                # A lost lock file must not stop the in-process gate from being
                # returned; the cross-process layer re-creates it on next use.
                pass
        try:
            self._gate.release()
        except ValueError:
            # BoundedSemaphore rejects releasing more times than acquired.
            # Swallowing it hides a corrupted cap, so surface it as a metric.
            _record_over_release(self.group)

    def __enter__(self) -> "RegistrationStageLease":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.release()
        return False

    def __repr__(self) -> str:
        state = "released" if self._released else "held"
        return f"<RegistrationStageLease {self.group} {state} waited={self.waited_ms:.1f}ms>"


def mark_registration_rate_limited(retry_after_seconds: float = 300.0, egress: str = "") -> float:
    """Pause auth-flow admissions after a 429, scoped to ``egress`` when known."""
    from ..transport.backoff import mark_rate_limited

    return mark_rate_limited(retry_after_seconds, egress=egress)


def rate_limit_egress_key(proxy: object) -> str:
    """Credential-free circuit key for one exit; empty when no proxy is known."""
    from ..transport.backoff import egress_key

    return egress_key(proxy)


def clear_registration_rate_limit(egress: str | None = None) -> None:
    from ..transport.backoff import clear_rate_limit

    clear_rate_limit(egress)


def registration_rate_limit_remaining(egress: str = "") -> float:
    from ..transport.backoff import rate_limit_remaining

    return rate_limit_remaining(egress)


def _raise_if_registration_rate_limited(group: str, egress: str = "") -> None:
    if group != "auth":
        return
    remaining = registration_rate_limit_remaining(egress)
    if remaining > 0:
        raise RuntimeError(f"registration_rate_limit_circuit_open:retry_after={remaining:.0f}s")


def _record_transition(group: str, waited_ms: float) -> None:
    with _metrics_lock:
        metrics = _metrics.setdefault(group, {"transitions": 0, "wait_ms": 0.0, "over_releases": 0})
        metrics["transitions"] += 1
        metrics["wait_ms"] += round(waited_ms, 3)


def _record_over_release(group: str) -> None:
    with _metrics_lock:
        metrics = _metrics.setdefault(group, {"transitions": 0, "wait_ms": 0.0, "over_releases": 0})
        metrics["over_releases"] += 1


def acquire_registration_stage(stage: str, egress: str = "") -> RegistrationStageLease | None:
    """Acquire the gate for ``stage`` and return the lease the caller owns.

    Returns ``None`` when the stage is not concurrency-gated, so callers can
    treat "no gate" and "gate held" uniformly. The caller **must** release the
    returned lease; a leak holds one permit for the rest of the process life
    but never satisfies another caller by accident, which is exactly what the
    previous context-local ownership got wrong.
    """
    group = _STAGE_GROUPS.get(str(stage or ""), "")
    if not group:
        return None

    _raise_if_registration_rate_limited(group, egress)

    gate = _gate_for(group)
    cross = _cross_gate_for(group)
    started = time.perf_counter()
    if not gate.acquire(timeout=_LOCAL_GATE_TIMEOUT_SECONDS):
        raise RuntimeError(
            f"registration stage gate '{group}' stayed saturated locally for over {_LOCAL_GATE_TIMEOUT_SECONDS}s"
        )
    try:
        _raise_if_registration_rate_limited(group, egress)
    except Exception:  # broad-except: compat
        gate.release()
        raise
    cross_handle = None
    if cross is not None:
        try:
            cross_handle = cross.acquire(timeout=_CROSS_GATE_TIMEOUT_SECONDS)
        except GateTimeoutError as exc:
            gate.release()
            raise RuntimeError(
                f"registration stage gate '{group}' stayed saturated across processes "
                f"for over {_CROSS_GATE_TIMEOUT_SECONDS}s"
            ) from exc
        except BaseException:
            # Any other failure (missing lock dir, permission, interrupt) must
            # still return the in-process permit.
            gate.release()
            raise
    waited_ms = (time.perf_counter() - started) * 1000
    _record_transition(group, waited_ms)
    return RegistrationStageLease(group, gate, cross, waited_ms, cross_handle)


def registration_stage_metrics(reset: bool = False) -> dict[str, dict[str, float]]:
    """Return a copy of cumulative stage-gate wait metrics (cleared when ``reset``)."""
    with _metrics_lock:
        snapshot = copy.deepcopy(_metrics)
        if reset:
            _metrics.clear()
        return snapshot


def registration_stage_group(stage: str) -> str:
    return _STAGE_GROUPS.get(str(stage or ""), "")


def _stage_cap(group: str) -> int:
    _raw_registration: object = CFG.get("registration")
    registration: dict = _raw_registration if isinstance(_raw_registration, dict) else {}
    _raw_values: object = registration.get("stage_concurrency")
    values: dict = _raw_values if isinstance(_raw_values, dict) else {}
    default = _DEFAULT_CAPS.get(group, 4)
    try:
        return max(1, min(int(values.get(group) or default), 20))
    except (TypeError, ValueError):
        return default


def _stage_concurrency_cfg() -> dict[str, Any]:
    _raw_registration: object = CFG.get("registration")
    registration: dict = _raw_registration if isinstance(_raw_registration, dict) else {}
    _raw_values: object = registration.get("stage_concurrency")
    values: dict = _raw_values if isinstance(_raw_values, dict) else {}
    return values if isinstance(values, dict) else {}


def _gate_for(group: str) -> threading.BoundedSemaphore:
    key = (group, _stage_cap(group))
    with _gate_lock:
        return _stage_gates.setdefault(key, threading.BoundedSemaphore(key[1]))


def _cross_gate_for(group: str) -> CrossProcessSemaphore | None:
    if not coerce_flag(_stage_concurrency_cfg().get("cross_process", True), True):
        return None
    key = (group, _stage_cap(group))
    with _gate_lock:
        if key in _cross_gates:
            return _cross_gates[key]
        retry_at = _cross_gate_retry_at.get(key, 0.0)
        if retry_at > time.time():
            # A recent attempt failed; the in-process semaphore still applies,
            # so return "no cross-process gate" without hammering the lock dir.
            return None
        try:
            _cross_gates[key] = CrossProcessSemaphore(
                f"registration_{group}",
                key[1],
                base_dir=runtime_file(CFG, ""),
            )
        except OSError as exc:
            _cross_gate_retry_at[key] = time.time() + _CROSS_GATE_RETRY_SECONDS
            _LOGGER.warning(
                "registration stage gate %r has no cross-process lock (%s); "
                "the in-process cap still applies, retrying in %.0fs",
                group,
                type(exc).__name__,
                _CROSS_GATE_RETRY_SECONDS,
            )
            return None
        _cross_gate_retry_at.pop(key, None)
        return _cross_gates[key]
