"""Durable, deduplicated and bounded account-health background queue."""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Callable, Mapping

from .account_health import (
    AccountHealthResult,
    HealthCheckKind,
    liveness_health_result,
    plan_health_result,
    sanitize_health_details,
)
from ..config import CFG
from ..kernel.paths import runtime_file

logger = logging.getLogger(__name__)

_LOCK = threading.Lock()
_WORKER_LOCK = threading.Lock()
_WORKER: threading.Thread | None = None
_TRANSIENT: dict[str, dict[str, Any]] = {}
_ACTIVE = {"pending", "running"}
_TERMINAL = {"completed", "failed", "cancelled"}
_PENDING_TTL_SECONDS = 6 * 60 * 60
_LEASE_SECONDS = 120
_HEARTBEAT_SECONDS = 30
#: How many finished jobs accumulate before the queue file is rewritten. One write
#: per batch instead of one per job is the difference between O(n) and O(n^2).
_UPDATE_FLUSH_EVERY = 16


def queue_path() -> Path:
    return runtime_file(CFG, "account_health") / "queue.json"


def enqueue_account_health(
    email: str,
    kind: str,
    *,
    source: str = "",
    force: bool = False,
    auto_start: bool = True,
    max_pending: int = 1000,
    transient: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    normalized_email = str(email or "").strip().lower()
    normalized_kind = str(kind or "").strip().lower()
    if not normalized_email:
        raise ValueError("account_health_missing_email")
    if normalized_kind not in {item.value for item in HealthCheckKind}:
        raise ValueError(f"account_health_unknown_kind:{normalized_kind}")
    now = int(time.time())
    with _LOCK:
        items = _load_unlocked()
        duplicate = next(
            (
                item
                for item in reversed(items)
                if item.get("email") == normalized_email
                and item.get("kind") == normalized_kind
                and (
                    item.get("status") in _ACTIVE
                    or (
                        not force and item.get("status") == "completed" and now - int(item.get("updated_at") or 0) < 300
                    )
                )
            ),
            None,
        )
        if duplicate is not None:
            return _public_item(duplicate)
        active_count = sum(item.get("status") in _ACTIVE for item in items)
        if active_count >= max(1, int(max_pending or 1)):
            raise RuntimeError("account_health_queue_full")
        item = {
            "id": uuid.uuid4().hex,
            "email": normalized_email,
            "kind": normalized_kind,
            "source": str(source or "").strip(),
            "status": "pending",
            "attempts": 0,
            "created_at": now,
            "updated_at": now,
            "last_error": "",
            "result": {},
        }
        items.append(item)
        _write_unlocked(items)
        if transient:
            _TRANSIENT[item["id"]] = dict(transient)
    queued = _public_item(item)
    _emit(queued, "queued")
    if auto_start:
        start_account_health_worker()
    return queued


def enqueue_post_registration_checks(
    account: Mapping[str, Any],
    *,
    source: str = "registration",
    config: Mapping[str, Any] | None = None,
    include_plan: bool = True,
    include_deep_liveness: bool | None = None,
) -> list[dict[str, Any]]:
    email = str(account.get("email") or "").strip().lower()
    if not email or not account.get("success"):
        return []
    _raw_root: object = config
    root: Mapping = _raw_root if isinstance(_raw_root, Mapping) else {}
    _raw_health: object = root.get("account_health")
    health = _raw_health if isinstance(_raw_health, Mapping) else {}
    enabled = _as_bool(health.get("post_registration_enabled", True))
    if not enabled:
        return []
    workers = max(1, min(int(health.get("workers") or 2), 8))
    max_pending = max(1, min(int(health.get("max_pending") or 1000), 10000))
    jobs: list[dict[str, Any]] = []
    if include_plan:
        jobs.append(
            enqueue_account_health(
                email,
                HealthCheckKind.PLAN.value,
                source=source,
                auto_start=False,
                max_pending=max_pending,
            )
        )
    deep_liveness_enabled = (
        _as_bool(health.get("post_registration_deep_liveness", True))
        if include_deep_liveness is None
        else bool(include_deep_liveness)
    )
    if deep_liveness_enabled:
        jobs.append(
            enqueue_account_health(
                email,
                HealthCheckKind.DEEP_LIVENESS.value,
                source=source,
                auto_start=False,
                max_pending=max_pending,
            )
        )
    if jobs:
        start_account_health_worker(workers=workers)
    return jobs


def process_account_health_jobs(
    *,
    workers: int = 2,
    limit: int = 0,
    handler: Callable[[dict[str, Any]], AccountHealthResult | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    max_workers = max(1, min(int(workers or 1), 8))
    with _LOCK:
        items = _load_unlocked()
        pending = [item for item in items if item.get("status") == "pending"]
        pending.sort(key=lambda item: int(item.get("created_at") or 0))
        selected: list[dict[str, Any]] = []
        selected_emails: set[str] = set()
        for item in pending:
            email = str(item.get("email") or "")
            if email in selected_emails:
                continue
            selected.append(item)
            selected_emails.add(email)
        pending = selected
        if limit > 0:
            pending = pending[: int(limit)]
        claimed_ids = {item["id"] for item in pending}
        now = int(time.time())
        lease_ids: dict[str, str] = {}
        for item in items:
            if item.get("id") in claimed_ids:
                lease_id = uuid.uuid4().hex
                item["status"] = "running"
                item["attempts"] = int(item.get("attempts") or 0) + 1
                item["updated_at"] = now
                item["worker_pid"] = os.getpid()
                item["lease_id"] = lease_id
                item["heartbeat_at"] = now
                item["lease_expires_at"] = now + _LEASE_SECONDS
                lease_ids[str(item["id"])] = lease_id
        if claimed_ids:
            _write_unlocked(items)
    if not pending:
        return {"ok": True, "processed": 0, "completed": 0, "failed": 0, "results": []}

    run = handler or _handle_job
    results: list[dict[str, Any]] = []
    heartbeat_stop = threading.Event()
    heartbeat = threading.Thread(
        target=_heartbeat_claimed_jobs,
        args=(lease_ids, heartbeat_stop),
        name="account-health-heartbeat",
        daemon=True,
    )
    heartbeat.start()
    pending_changes: list[tuple[str, dict[str, Any]]] = []
    pending_fallback: dict[str, dict[str, Any]] = {}

    def _flush() -> None:
        """Persist the queued job outcomes in ONE queue read-modify-write."""
        if not pending_changes:
            return
        updated_by_id = _update_many(pending_changes)
        pending_changes.clear()
        for queue_id, fallback in pending_fallback.items():
            updated = updated_by_id.get(queue_id) or fallback
            _TRANSIENT.pop(queue_id, None)
            _emit(updated, str(updated.get("status") or "failed"))
            results.append(updated)
        pending_fallback.clear()

    try:
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="account-health") as executor:
            futures = {executor.submit(run, dict(item)): item for item in pending}
            for future in as_completed(futures):
                item = futures[future]
                queue_id = str(item.get("id") or "")
                try:
                    value = future.result()
                    result = value.to_dict() if isinstance(value, AccountHealthResult) else dict(value or {})
                    # Keep the queue safe even for injected/plugin handlers;
                    # the built-in result type is not the only producer.
                    result = sanitize_health_details(result)
                    pending_changes.append((queue_id, {"status": "completed", "result": result, "last_error": ""}))
                    pending_fallback[queue_id] = {**item, "status": "completed", "result": result}
                except Exception as exc:
                    error_text = f"{type(exc).__name__}:{str(exc)[:300]}"
                    pending_changes.append((queue_id, {"status": "failed", "result": {}, "last_error": error_text}))
                    pending_fallback[queue_id] = {**item, "status": "failed", "result": {}, "last_error": error_text}
                if len(pending_changes) >= _UPDATE_FLUSH_EVERY:
                    _flush()
            _flush()
    finally:
        # A worker error must not drop outcomes that were already produced.
        _flush()
        heartbeat_stop.set()
        heartbeat.join(timeout=1.0)
    completed = sum(item.get("status") == "completed" for item in results)
    return {
        "ok": completed == len(results),
        "processed": len(results),
        "completed": completed,
        "failed": len(results) - completed,
        "results": results,
    }


def start_account_health_worker(*, workers: int = 2) -> bool:
    recover_account_health_queue()
    global _WORKER
    with _WORKER_LOCK:
        if _WORKER is not None and _WORKER.is_alive():
            return False
        _WORKER = threading.Thread(
            target=_background_loop,
            kwargs={"workers": max(1, min(int(workers or 1), 8))},
            name="account-health-coordinator",
            daemon=False,
        )
        _WORKER.start()
        return True


def recover_account_health_queue(*, pending_ttl_seconds: int = _PENDING_TTL_SECONDS) -> dict[str, int]:
    """Recover dead workers and expire abandoned pending jobs at startup."""
    now = int(time.time())
    recovered = 0
    expired = 0
    with _LOCK:
        items = _load_unlocked(recover_running=False)
        changed = False
        for item in items:
            status = str(item.get("status") or "").strip().lower()
            age = now - int(item.get("updated_at") or item.get("created_at") or 0)
            if status == "pending" and age > max(60, int(pending_ttl_seconds or _PENDING_TTL_SECONDS)):
                item["status"] = "failed"
                item["last_error"] = "queue_item_expired"
                item["updated_at"] = now
                expired += 1
                changed = True
            elif status == "running":
                pid = int(item.get("worker_pid") or 0)
                lease_expires_at = int(item.get("lease_expires_at") or 0)
                lease_expired = lease_expires_at > 0 and now >= lease_expires_at
                legacy_stale = lease_expires_at <= 0 and age > 1800
                if lease_expired or legacy_stale or not _pid_alive(pid):
                    item["status"] = "pending"
                    item["last_error"] = "recovered_interrupted_worker"
                    item["updated_at"] = now
                    item.pop("worker_pid", None)
                    item.pop("lease_id", None)
                    item.pop("heartbeat_at", None)
                    item.pop("lease_expires_at", None)
                    recovered += 1
                    changed = True
        if changed:
            _write_unlocked(items)
    return {"recovered": recovered, "expired": expired}


#: ``ThreadPoolExecutor.submit`` raises this once the interpreter starts tearing
#: down; the message is the only stable marker CPython offers, so it is matched
#: rather than swallowing every ``RuntimeError`` from the queue.
SHUTDOWN_SUBMIT_ERROR = "cannot schedule new futures after interpreter shutdown"


def _background_loop(*, workers: int) -> None:
    """Drain the queue on a daemon thread until it is empty -- or unloadable.

    The daemon is reclaimed at interpreter shutdown, which can land *inside*
    ``process_account_health_jobs`` after it has created its executor. CPython
    then raises ``RuntimeError(SHUTDOWN_SUBMIT_ERROR)`` on ``submit``, and an
    unhandled daemon exception printed a traceback to stderr **after** the batch
    summary -- observed on a 5/5-successful run (2026-11-19), where it reads like
    a failure to anyone scanning the log for errors. Nothing is lost by stopping:
    the pending jobs are already persisted for the next run.
    """
    global _WORKER
    try:
        while True:
            try:
                summary = process_account_health_jobs(workers=workers)
            except RuntimeError as exc:
                if SHUTDOWN_SUBMIT_ERROR not in str(exc):
                    raise
                logger.debug("account-health worker stopped at interpreter shutdown")
                return
            if not summary.get("processed"):
                return
    finally:
        with _WORKER_LOCK:
            if _WORKER is threading.current_thread():
                _WORKER = None


def _handle_job(job: dict[str, Any]) -> AccountHealthResult:
    from ..storage import get_account_record, mark_account_health_result

    email = str(job.get("email") or "").strip().lower()
    record = get_account_record(email)
    if not record:
        result = AccountHealthResult(
            email=email,
            check=str(job.get("kind") or ""),
            state="failed",
            ok=False,
            error="account_not_found",
        )
        return result
    transient = _TRANSIENT.get(str(job.get("id") or ""), {})
    proxy = transient.get("proxy")

    if job.get("kind") == HealthCheckKind.PLAN.value:
        from .promotion_batch import refresh_promotion_statuses

        report = refresh_promotion_statuses(
            emails=[email],
            workers=1,
            proxy=proxy,
        )
        item = _single_report_item(report, email)
        _raw_probe: object = item.get("probe")
        probe: Mapping = _raw_probe if isinstance(_raw_probe, Mapping) else {}
        if not probe:
            probe = {
                "ok": False,
                "promotion_status": "检测失败",
                "error": str(report.get("error") or "plan_check_failed")[:300],
            }
        result = plan_health_result(email, probe)
        persisted = bool(item.get("persisted") and mark_account_health_result(email, result.to_dict()))
        return result.with_persisted(persisted)

    from .recovery_batch import refresh_local_quota_statuses
    from .account_health import resolve_account_health_budgets

    budgets = resolve_account_health_budgets(CFG)
    report = refresh_local_quota_statuses(
        emails=[email],
        workers=1,
        proxy=proxy,
        relogin_on_401=True,
        relogin_mode="auto",
        relogin_timeout=budgets["relogin_timeout"],
        batch_timeout=budgets["batch_timeout"],
        account_timeout=budgets["account_timeout"],
    )
    item = _single_report_item(report, email)
    _raw_initial: object = item.get("probe")
    initial: Mapping = _raw_initial if isinstance(_raw_initial, Mapping) else {}
    _raw_recovery: object = item.get("relogin")
    recovery: Mapping = _raw_recovery if isinstance(_raw_recovery, Mapping) else {}
    # The batch workflow replaces ``probe`` with the verified post-recovery
    # observation on success. Preserve both meanings in the unified contract.
    final = dict(initial)
    result = liveness_health_result(email, initial, recovery=recovery, final_probe=final)
    persisted = bool(item.get("persisted") and mark_account_health_result(email, result.to_dict()))
    return result.with_persisted(persisted)


def _single_report_item(report: Mapping[str, Any], email: str) -> dict[str, Any]:
    """Return the requested row from a one-account workflow report."""
    normalized = str(email or "").strip().lower()
    for item in report.get("results", []) if isinstance(report, Mapping) else []:
        if not isinstance(item, Mapping):
            continue
        if str(item.get("email") or "").strip().lower() == normalized:
            return dict(item)
    return {}


def _apply_changes(item: dict[str, Any], changes: Mapping[str, Any]) -> None:
    """Mutate one queue item in place: the payload, the stamp, and lease release."""
    item.update(changes)
    item["updated_at"] = int(time.time())
    if item.get("status") in _TERMINAL:
        item.pop("worker_pid", None)
        item.pop("lease_id", None)
        item.pop("heartbeat_at", None)
        item.pop("lease_expires_at", None)


def _update(queue_id: str, **changes: Any) -> dict[str, Any]:
    with _LOCK:
        items = _load_unlocked()
        item = next((value for value in items if value.get("id") == queue_id), None)
        if item is None:
            raise KeyError(f"account_health_job_not_found:{queue_id}")
        _apply_changes(item, changes)
        _write_unlocked(items)
        return _public_item(item)


def _update_many(changes: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, dict[str, Any]]:
    """Apply many status changes in **one** read-modify-write of the queue file.

    The batch path used to call :func:`_update` once per finished job, which reads,
    parses and rewrites the whole queue JSON every time -- measured 12.5 ms per job
    on a 200-row queue (2.26 s for the batch), i.e. O(n^2) in the queue length.
    Ids that no longer exist are skipped; the caller keeps its own fallback row.
    """
    if not changes:
        return {}
    with _LOCK:
        items = _load_unlocked()
        by_id = {str(value.get("id")): value for value in items}
        updated: dict[str, dict[str, Any]] = {}
        for queue_id, item_changes in changes:
            item = by_id.get(str(queue_id))
            if item is None:
                continue
            _apply_changes(item, item_changes)
            updated[str(queue_id)] = _public_item(item)
        if updated:
            _write_unlocked(items)
        return updated


def _load_unlocked(*, recover_running: bool = True) -> list[dict[str, Any]]:
    path = queue_path()
    if not path.is_file():
        return []
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        items = [dict(item) for item in value if isinstance(item, dict)] if isinstance(value, list) else []
        now = int(time.time())
        recovered = False
        for item in items:
            if not recover_running:
                continue
            if item.get("status") != "running":
                continue
            pid = int(item.get("worker_pid") or 0)
            lease_expires_at = int(item.get("lease_expires_at") or 0)
            lease_expired = lease_expires_at > 0 and now >= lease_expires_at
            legacy_stale = lease_expires_at <= 0 and now - int(item.get("updated_at") or 0) > 1800
            if lease_expired or legacy_stale or not _pid_alive(pid):
                item["status"] = "pending"
                item["last_error"] = "recovered_interrupted_worker"
                item["updated_at"] = now
                item.pop("worker_pid", None)
                item.pop("lease_id", None)
                item.pop("heartbeat_at", None)
                item.pop("lease_expires_at", None)
                recovered = True
        if recovered:
            _write_unlocked(items)
        return items
    except (OSError, TypeError, ValueError):
        return []


def _write_unlocked(items: list[dict[str, Any]]) -> None:
    path = queue_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)


def _public_item(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: item.get(key)
        for key in (
            "id",
            "email",
            "kind",
            "source",
            "status",
            "attempts",
            "created_at",
            "updated_at",
            "heartbeat_at",
            "lease_expires_at",
            "last_error",
            "result",
        )
    }


def _heartbeat_claimed_jobs(
    lease_ids: Mapping[str, str],
    stop: threading.Event,
) -> None:
    """Renew claimed job leases until their worker futures finish."""
    while not stop.wait(_HEARTBEAT_SECONDS):
        now = int(time.time())
        with _LOCK:
            items = _load_unlocked()
            changed = False
            for item in items:
                queue_id = str(item.get("id") or "")
                if (
                    item.get("status") == "running"
                    and queue_id in lease_ids
                    and item.get("lease_id") == lease_ids[queue_id]
                ):
                    item["heartbeat_at"] = now
                    item["updated_at"] = now
                    item["lease_expires_at"] = now + _LEASE_SECONDS
                    changed = True
            if changed:
                _write_unlocked(items)


def _emit(item: Mapping[str, Any], status: str) -> None:
    try:
        from ..desktop.ipc import emit_event

        emit_event(
            {
                "domain": "account_health",
                "run_id": item.get("id", ""),
                "account_ref": item.get("email", ""),
                "stage": item.get("kind", ""),
                "status": status,
                "detail": str(item.get("last_error") or ""),
            }
        )
    except Exception:
        pass


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() not in {"", "0", "false", "no", "off"}


_STILL_ACTIVE = 259
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_WINDOWS_KERNEL32 = None


def _windows_kernel32():
    """Return a lazily bound kernel32 handle, or None off Windows."""
    global _WINDOWS_KERNEL32
    if os.name != "nt":
        return None
    if _WINDOWS_KERNEL32 is None:
        try:
            import ctypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            _WINDOWS_KERNEL32 = kernel32
        except Exception:
            _WINDOWS_KERNEL32 = False
    return _WINDOWS_KERNEL32 or None


def _windows_pid_alive(pid: int) -> bool:
    kernel32 = _windows_kernel32()
    if kernel32 is None:
        return False
    import ctypes

    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return int(code.value) == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _pid_alive(pid: int) -> bool:
    """Return True when *pid* is still running.

    ``os.kill(pid, 0)`` is NOT a liveness probe on Windows: signal 0 aliases
    ``signal.CTRL_C_EVENT``, so the call maps to ``GenerateConsoleCtrlEvent``
    and broadcasts Ctrl+C to that process group.  CI runners start step
    processes with ``CREATE_NEW_PROCESS_GROUP``, which makes the current pid a
    process group id - so probing our own worker pid injected a spurious
    Ctrl+C and aborted the whole test session with KeyboardInterrupt.
    """
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


__all__ = [
    "enqueue_account_health",
    "enqueue_post_registration_checks",
    "process_account_health_jobs",
    "queue_path",
    "start_account_health_worker",
]
