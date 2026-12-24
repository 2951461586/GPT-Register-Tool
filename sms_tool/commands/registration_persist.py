"""Durable persistence for completed registration results.

Split out of ``commands/registration.py`` (2026-12-20 deep scan D3);
the parent module re-exports every name so the CLI/patch surface is unchanged.
"""

from __future__ import annotations

from .registration_contract import SAVED_SESSION_MARKER, RegistrationCommandContext

from ..kernel.sanitizer import mask_account
from ..operation_journal import PaymentOperationConflict
from ..operation_journal import PaymentOperationStore
from ..registration.funnel import summarize_registration_funnel
from ..registration.protocol_helpers import _safe_float
from ..registration.protocol_helpers import _safe_int
from .helpers import safe_print
from collections.abc import Iterable
from collections.abc import Mapping
from typing import Any
import json
import os
import re
import time

from .registration_promotion import AsyncPromotionQueue, _dispatch_post_save_promotion, merge_promotion_reports

_PERSISTENCE_KEY = "_registration_persistence"


def registration_pipeline_timing(pipeline_started, mailbox_seconds, register_started):
    now = time.time()
    return {
        "mailbox_load_seconds": round(_safe_float(mailbox_seconds, 0.0), 2),
        "registration_batch_seconds": round(max(0.0, now - register_started), 2),
        "total_seconds": round(max(0.0, now - pipeline_started), 2),
    }


def _account_pipeline_timing(result: Any, fallback: Mapping[str, Any]) -> dict[str, Any]:
    """Prefer per-account registration timing so batch rows do not accumulate round wall-clock."""
    timing = result.get("timing") if isinstance(result, Mapping) else None
    account_seconds = _safe_float(timing.get("total_seconds"), 0.0) if isinstance(timing, Mapping) else 0.0
    if account_seconds > 0.0:
        mailbox_load = round(_safe_float(fallback.get("mailbox_load_seconds"), 0.0), 2)
        return {
            "mailbox_load_seconds": mailbox_load,
            "registration_batch_seconds": round(account_seconds, 2),
            "total_seconds": round(mailbox_load + account_seconds, 2),
        }
    return dict(fallback)


def persist_registration_result(
    args,
    data,
    base_dir,
    ctx: RegistrationCommandContext,
    *,
    pipeline_timing=None,
    promotion_queue: AsyncPromotionQueue | None = None,
):
    """Persist one completed registration result behind a cross-process durable
    idempotency boundary.

    The in-memory ``_PERSISTENCE_KEY`` marker (in ``_persist_registration_result_core``)
    keeps retries idempotent *within* a process. This wrapper adds the durable layer:
    a ``PaymentOperationStore`` record keyed by ``email|batch`` acquires a cross-process
    lock and replays the same guard used for payments, so two processes (or a restart
    mid-batch) cannot double-write the session file, upsert the row, or re-enqueue the
    health check. A successful persist is finalized (replays blocked). A
    pre-side-effect failure is finalized as retryable, so a later finalization
    pass can safely replay it without leaving a permanent ``running`` journal.
    """
    identity = (data.get("email") or data.get("phone") or "unknown") if isinstance(data, dict) else "unknown"
    batch_id = str(getattr(args, "registration_batch_id", "") or "")
    # Cheap in-process guard: this exact result object was already persisted in this
    # process (save_registration_results re-emits the same data objects). The durable
    # journal below is only for cross-process / restart dedup, so skip it here.
    marker = data.get(_PERSISTENCE_KEY) if isinstance(data, dict) else None
    if isinstance(marker, dict) and marker.get("status") == "complete":
        return marker

    store = PaymentOperationStore.from_config(ctx.runtime_config)
    try:
        op = store.begin(
            payment_method="registration",
            operation="persist_result",
            idempotency_key=f"{identity}|{batch_id}",
        )
    except PaymentOperationConflict as conflict:
        previous = conflict.record
        return {
            "status": "complete",
            "session_saved": _safe_int(previous.get("session_saved"), 0),
            "db_saved": _safe_int(previous.get("db_saved"), 0),
            "import_email": str(data.get("email") or "") if isinstance(data, dict) else "",
            "durable_conflict": True,
        }

    try:
        result = _persist_registration_result_core(
            args,
            data,
            base_dir,
            ctx,
            pipeline_timing=pipeline_timing,
            promotion_queue=promotion_queue,
        )
    except Exception as exc:
        # A persistence failure (e.g. a temporary DB error) must surface as a
        # retryable terminal journal state, not propagate or leave ``running``
        # forever. The retry can re-acquire the lock from the failed record.
        op.finish(
            {
                "ok": False,
                "status": "failed",
                "error": str(exc),
                "error_code": f"persist_result_{type(exc).__name__.lower()}",
                "error_stage": "persist_result",
                "retryable": True,
                "side_effect_started": False,
            }
        )
        return {
            "status": "failed",
            "session_saved": 0,
            "db_saved": 0,
            "import_email": str(data.get("email") or "") if isinstance(data, dict) else "",
            "error": str(exc)[:500],
        }

    # Finalize only when the core durably persisted the account row (db_saved == 1).
    # A logical failure (success=False) leaves db_saved 0 and must not be finalized, and
    # an upsert error leaves db_saved 0 even if the session file was written; in both cases
    # leave the durable record running so an in-process / cross-process retry can re-acquire
    # the lock and attempt the side effects again.
    committed = isinstance(result, dict) and bool(result.get("db_saved"))
    if committed:
        # Carry the real side-effect counts onto the journal record so a later
        # durable-conflict replay (e.g. save_registration_results re-persisting the
        # same account, or a cross-process resume) reports accurate totals instead of 0.
        op.record["session_saved"] = _safe_int(result.get("session_saved"), 0)
        op.record["db_saved"] = _safe_int(result.get("db_saved"), 0)
        op.finish({"ok": True, "status": "completed", "side_effect_started": True})
    else:
        # Logical registration failures are terminal for this persistence
        # attempt, but remain explicitly retryable because no side effect was
        # committed and a later finalization pass may safely replay them.
        op.finish(
            {
                "ok": False,
                "status": "failed",
                "error": str(result.get("error") or "registration_result_not_persisted"),
                "error_code": "registration_result_not_persisted",
                "error_stage": "persist_result",
                "retryable": True,
                "side_effect_started": False,
            }
        )
    return result


def _result_at_probe_ok(data: Mapping[str, Any]) -> bool:
    """Return True when the registration result already proved AT HTTP 200."""
    response = data.get("response")
    quota = data.get("quota")
    candidates = (
        data.get("at_probe"),
        response.get("access_token_probe") if isinstance(response, Mapping) else None,
        quota.get("last_result") if isinstance(quota, Mapping) else None,
    )
    return any(isinstance(probe, Mapping) and _safe_int(probe.get("status_code"), 0) == 200 for probe in candidates)


def _hydrate_result_metadata(args, data: dict[str, Any], pipeline_timing: Any) -> str:
    batch_id = str(getattr(args, "registration_batch_id", "") or "")
    data["batch_id"] = batch_id
    if not str(data.get("registration_driver") or "").strip():
        resolved_driver = str(getattr(args, "registration_driver", "") or "").strip()
        if not resolved_driver and str(data.get("registration_mode") or "").strip().lower() != "browser":
            resolved_driver = "protocol"
        if resolved_driver:
            data["registration_driver"] = resolved_driver
    if isinstance(pipeline_timing, dict):
        data["pipeline_timing"] = dict(pipeline_timing)
    return batch_id


def _audit_registration_once(
    audit_fn: Any,
    data: dict[str, Any],
    marker: dict[str, Any],
    *,
    key: str,
    batch_id: str,
    state: str,
    runtime_config: Any,
) -> None:
    if not marker.get(key):
        audit_fn(data, batch_id=batch_id, state=state, runtime_config=runtime_config)
        marker[key] = True


def _write_session_file_atomic(out_path: str, session_data: dict[str, Any]) -> None:
    temp_path = f"{out_path}.{os.getpid()}.tmp"
    try:
        with open(temp_path, "w", encoding="utf-8") as file_handle:
            json.dump(session_data, file_handle, ensure_ascii=False, indent=2)
        os.replace(temp_path, out_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def _audit_pending_on_persist_failure(
    audit_fn: Any,
    data: dict[str, Any],
    marker: dict[str, Any],
    *,
    batch_id: str,
    partial_registered: bool,
    runtime_config: Any,
) -> None:
    if marker.get("active_audited") or marker.get("failure_audited"):
        return
    try:
        _audit_registration_once(
            audit_fn,
            data,
            marker,
            key="pending_audited",
            batch_id=batch_id,
            state="partial_registered" if partial_registered else "pending",
            runtime_config=runtime_config,
        )
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        pass


def _persist_failure_result(data, marker, *, batch_id, ctx, record_registration_audit):
    """Early-return persistence for a run that did not register."""
    failed_email = data.get("email") or data.get("phone") or "unknown"
    failed_error = str(data.get("error") or "registration_failed")
    if not marker.get("failure_reported"):
        safe_print(f"[!] Registration failed for {mask_account(failed_email)}: {failed_error[:500]}")
        marker["failure_reported"] = True
    if not marker.get("failure_audited"):
        record_registration_audit(
            data,
            batch_id=batch_id,
            state="terminal" if "account_deactivated" in failed_error.lower() else "failed",
            runtime_config=ctx.runtime_config,
        )
        marker["failure_audited"] = True
    if "account_deactivated" in failed_error.lower() and not marker.get("dead_remail_recorded"):
        try:
            from ..providers.mailbox_remail import record_dead_remail_account

            record_dead_remail_account(data, reason="account_deactivated")
        except Exception:
            pass
        marker["dead_remail_recorded"] = True
    if failed_error == "phone_already_registered_or_login_redirect" and not marker.get("skip_reported"):
        safe_print("    Skipped: phone number already registered, not saving to database")
        marker["skip_reported"] = True
    marker["status"] = "complete"
    marker.pop("error_type", None)
    return marker


def _persist_partial_registration(session_data, marker, *, batch_id, ctx):
    """``partial_registered`` without a token: persist the row, keep ``json_path`` empty.

    No session exists to save, but the account row must still land: that row is
    exactly what the UI's "半注册" guard reads. ``build_session_file`` does not
    emit ``batch_id`` and the normal path sets it after the early return, so it
    is set here too -- measured 2026-09-15: all 71 ``partial_registered`` rows
    carried an empty ``batch_id`` and could not be grouped with their run.
    """
    session_data["registration_state"] = "partial_registered"
    session_data["batch_id"] = batch_id
    marker["db_saved"] = 1 if ctx.upsert_account(session_data, json_path="") else 0
    marker["db_completed"] = True
    marker["import_email"] = str(session_data.get("email") or "")
    marker["status"] = "complete"
    marker.pop("error_type", None)
    if not marker.get("partial_reported"):
        safe_print(
            "[*] Partial registration recorded (address already exists): "
            f"{mask_account(session_data.get('email') or '')}"
        )
        marker["partial_reported"] = True
    return marker


def _persist_unsaved_session(
    record_registration_audit,
    data,
    marker,
    session_data,
    *,
    batch_id,
    partial_registered,
    ctx,
):
    """No access token: either a partial row or an audit-only early return."""
    _audit_registration_once(
        record_registration_audit,
        data,
        marker,
        key="pending_audited",
        batch_id=batch_id,
        state="partial_registered" if partial_registered else "pending",
        runtime_config=ctx.runtime_config,
    )
    if partial_registered:
        return _persist_partial_registration(session_data, marker, batch_id=batch_id, ctx=ctx)
    if not marker.get("missing_token_reported"):
        safe_print("[!] Successful registration has no access_token; session file was not saved")
        marker["missing_token_reported"] = True
    marker["status"] = "complete"
    marker.pop("error_type", None)
    return marker


def _persist_saved_session(
    args,
    data,
    session_data,
    marker,
    *,
    base_dir,
    batch_id,
    deferred_probe,
    partial_registered,
    ctx,
    promotion_queue,
    record_registration_audit,
):
    """Save the session file, upsert the row, queue follow-ups, then audit."""
    session_data["batch_id"] = batch_id
    session_data["registration_state"] = (
        "at_probe_pending" if deferred_probe else ("partial_registered" if partial_registered else "active")
    )
    out_pattern = ctx.runtime_config.get("output", {}).get("filename_pattern", "session_{email}_{timestamp}.json")
    if not marker.get("session_path"):
        identifier = (session_data.get("email") or session_data.get("phone") or "unknown").replace("+", "")
        safe_identifier = re.sub(r"[^a-zA-Z0-9_.@-]+", "_", identifier)
        fname = out_pattern.format(
            email=safe_identifier,
            phone=safe_identifier,
            timestamp=int(time.time()),
        )
        marker["session_path"] = os.path.join(base_dir, fname)
    out_path = marker["session_path"]

    if not marker.get("session_written"):
        _write_session_file_atomic(out_path, session_data)
        marker["session_written"] = True
        marker["session_saved"] = 1

    if not marker.get("db_completed"):
        marker["db_saved"] = 1 if ctx.upsert_account(session_data, json_path=out_path) else 0
        marker["db_completed"] = True
    if marker.get("db_saved") and not deferred_probe and not marker.get("account_health_enqueued"):
        try:
            from ..accounts.account_health_queue import enqueue_post_registration_checks

            # Skip duplicate plan/deep_liveness probes when already run in this registration.
            at_probe_ok = _result_at_probe_ok(data)
            health_jobs = enqueue_post_registration_checks(
                session_data,
                source="registration",
                config=ctx.runtime_config,
                include_plan=not bool(getattr(args, "check_promotion_after_registration", False)),
                include_deep_liveness=False if at_probe_ok else None,
            )
            marker["account_health_jobs"] = [str(item.get("id") or "") for item in health_jobs if item.get("id")]
            marker["account_health_enqueued"] = True
        except Exception as exc:
            safe_print(f"[!] Post-registration health queue warning: {type(exc).__name__}")
    if (
        marker.get("db_saved")
        and not deferred_probe
        and getattr(args, "check_promotion_after_registration", False)
        and not marker.get("promotion_checked")
    ):
        _dispatch_post_save_promotion(args, ctx, str(session_data.get("email") or ""), marker, promotion_queue)
    _audit_registration_once(
        record_registration_audit,
        data,
        marker,
        key="active_audited",
        batch_id=batch_id,
        state="partial_registered" if partial_registered else ("at_probe_pending" if deferred_probe else "active"),
        runtime_config=ctx.runtime_config,
    )
    marker["import_email"] = str(session_data.get("email") or "")
    if not marker.get("saved_reported"):
        safe_print(f"[*] {SAVED_SESSION_MARKER} {out_path}")
        marker["saved_reported"] = True
    marker["status"] = "complete"
    marker.pop("error_type", None)
    return marker


def _persist_registration_result_core(
    args,
    data,
    base_dir,
    ctx: RegistrationCommandContext,
    *,
    pipeline_timing=None,
    promotion_queue: AsyncPromotionQueue | None = None,
):
    """Persist one completed registration result and make retries idempotent."""
    from ..storage import record_registration_audit

    if not isinstance(data, dict):
        return {"status": "complete", "session_saved": 0, "db_saved": 0, "import_email": ""}

    _raw_marker: object = data.get(_PERSISTENCE_KEY)
    marker = _raw_marker if isinstance(_raw_marker, dict) else {}
    if marker.get("status") == "complete":
        return marker

    batch_id = _hydrate_result_metadata(args, data, pipeline_timing)

    marker.setdefault("session_saved", 0)
    marker.setdefault("db_saved", 0)
    marker.setdefault("import_email", "")
    data[_PERSISTENCE_KEY] = marker

    deferred_probe = False
    partial_registered = False
    try:
        deferred_probe = str(data.get("registration_state") or "").strip().lower() in {
            "at_probe_pending",
            "at_probe_transport_unknown",
        } and bool(str(data.get("access_token") or "").strip())
        # 🔴 2026-09-15: ``partial_registered`` must be persisted too.
        #
        # The server has stated the address already exists; this run simply did
        # not get a session for it.  Skipping the upsert left ``accounts`` with
        # zero ``partial_registered`` rows while ``registration_audit`` held 330,
        # and the UI's "半注册" guards (``MainWindow.Register.cs`` /
        # ``MainWindow.Pools.cs``) read the *accounts* table -- so the guard
        # written to stop this address from being re-registered never fired, and
        # every batch re-selected it as an "unregistered mailbox" and spent
        # another email code.
        partial_registered = str(data.get("registration_state") or "").strip().lower() == "partial_registered"
        if not data.get("success", False) and not deferred_probe and not partial_registered:
            return _persist_failure_result(
                data,
                marker,
                batch_id=batch_id,
                ctx=ctx,
                record_registration_audit=record_registration_audit,
            )

        # Keep transport-unknown AT probes resumable. The account already has
        # an auth session, so persisting it is safer than replaying signup.
        data["registration_state"] = (
            "at_probe_pending" if deferred_probe else ("partial_registered" if partial_registered else "pending")
        )
        session_data = ctx.build_session_file(data)
        if not session_data.get("access_token"):
            return _persist_unsaved_session(
                record_registration_audit,
                data,
                marker,
                session_data,
                batch_id=batch_id,
                partial_registered=partial_registered,
                ctx=ctx,
            )
        os.makedirs(base_dir, exist_ok=True)
        return _persist_saved_session(
            args,
            data,
            session_data,
            marker,
            base_dir=base_dir,
            batch_id=batch_id,
            deferred_probe=deferred_probe,
            partial_registered=partial_registered,
            ctx=ctx,
            promotion_queue=promotion_queue,
            record_registration_audit=record_registration_audit,
        )
    except Exception as exc:
        _audit_pending_on_persist_failure(
            record_registration_audit,
            data,
            marker,
            batch_id=batch_id,
            partial_registered=partial_registered,
            runtime_config=ctx.runtime_config,
        )
        marker["status"] = "failed"
        marker["error_type"] = type(exc).__name__
        safe_print(
            "[!] Immediate registration persistence failed "
            f"({marker['error_type']}); it will be retried during finalization."
        )
        return marker


def build_registration_batch_summary(
    *,
    effective_count: Any,
    success_count: int,
    batch_id: str,
    saved_count: int,
    db_saved_count: int,
    quality: Mapping[str, Any] | None,
    promotion_report: Mapping[str, Any] | None,
    health_job_ids: Iterable[str],
    results: Iterable[Mapping[str, Any] | None],
    target_success: int = 0,
) -> dict[str, Any]:
    """Assemble the batch summary that both the CLI and the desktop host read.

    Pure on purpose: no persistence, no prints, no provider calls.  The caller
    (``save_registration_results``) owns the I/O and hands the already-computed
    numbers in; that keeps the payload shaped by one readable function instead
    of being the tail of a 90-line procedure.

    This dict is a **cross-language contract**, not an internal return value:
    ``SmsWorkbench.Interop.BackendResultInterpreter.BatchSummaryLabel`` reads
    ``total``/``success``/``failed`` off it and defaults every key it cannot
    find to ``0``, so a rename here degrades silently in the WPF label instead
    of failing loudly.  That reader also serves the liveness / promotion /
    qualification summaries (``unauthorized``, ``liveness_401``,
    ``persist_failed``, ...), which is why it is defensive at all.  Keep this
    key set stable -- additive changes only; ``test_registration_batch_summary_contract.py``
    pins it.
    """
    target = max(0, _safe_int(target_success, 0))
    total = _safe_int(effective_count, 0)
    return {
        "ok": (success_count >= target) if target > 0 else (success_count == effective_count),
        "batch_id": batch_id,
        "total": total,
        "success": success_count,
        "failed": max(0, total - success_count),
        "session_saved": saved_count,
        "db_saved": db_saved_count,
        "quality": quality,
        "promotion": promotion_report,
        "funnel": summarize_registration_funnel(
            results,
            attempted=effective_count,
            promotion=promotion_report,
        ),
        "health": {
            "queued": len(dict.fromkeys(health_job_ids)),
            "promotion_completed": promotion_report is not None,
            "promotion_ok": (bool(promotion_report.get("ok")) if isinstance(promotion_report, dict) else None),
        },
    }


def save_registration_results(
    args,
    results,
    effective_count,
    base_dir,
    pipeline_started,
    mailbox_seconds,
    register_seconds,
    ctx: RegistrationCommandContext,
):
    batch_id = str(getattr(args, "registration_batch_id", "") or "")
    pipeline_seconds = time.time() - pipeline_started
    pipeline_timing = {
        "mailbox_load_seconds": round(mailbox_seconds, 2),
        "registration_batch_seconds": round(register_seconds, 2),
        "total_seconds": round(pipeline_seconds, 2),
    }
    for data in filter(None, results):
        row_timing = _account_pipeline_timing(data, pipeline_timing)
        data["pipeline_timing"] = row_timing

    saved_count = 0
    db_saved_count = 0
    import_emails = []
    health_job_ids: list[str] = []
    inline_promotion: dict[str, Any] = {}
    for data in filter(None, results):
        outcome = persist_registration_result(
            args,
            data,
            base_dir,
            ctx,
            pipeline_timing=data.get("pipeline_timing") or pipeline_timing,
        )
        saved_count += _safe_int(outcome.get("session_saved"), 0)
        db_saved_count += _safe_int(outcome.get("db_saved"), 0)
        if outcome.get("import_email"):
            import_emails.append(outcome["import_email"])
            if isinstance(outcome.get("promotion_report"), Mapping):
                inline_promotion[str(outcome["import_email"]).strip().lower()] = outcome["promotion_report"]
        health_job_ids.extend(str(item) for item in (outcome.get("account_health_jobs") or []) if str(item or ""))

    success_count = sum(1 for r in results if r and r.get("success"))
    safe_print(f"[*] SQLite index: {ctx.database_path()} ({db_saved_count} record(s) upserted)")
    safe_print(
        f"\n[*] Done. {success_count}/{effective_count} registered successfully, {saved_count} session file(s) saved."
    )
    quality = None
    if getattr(args, "buy_remail_mailbox", False) or getattr(args, "remail_service_mode", None):
        from ..providers.mailbox_remail import record_remail_batch_quality

        quality = record_remail_batch_quality(batch_id, results, requested=effective_count)
        safe_print(
            f"[*] ReMail quality: deactivated={quality['account_deactivated']}/"
            f"{quality['requested']} halt={quality['halt_replenishment']}"
        )

    promotion_report = None
    if getattr(args, "check_promotion_after_registration", False) and import_emails:
        # Accounts already probed right after their own save keep that result:
        # re-probing at batch end would overwrite it with ``AT失效``.  Only the
        # leftovers (deferred AT probe, replayed persistence) are probed here.
        leftover = [email for email in import_emails if str(email).strip().lower() not in inline_promotion]
        leftover_report = None
        if leftover:
            leftover_report = ctx.check_registered_promotions(
                leftover,
                workers=max(1, _safe_int(getattr(args, "workers", 4) or 4, 4)),
                # Post-registration promotion checks use the account-health lane.
                # Passing the signup proxy here defeats that isolation and can
                # immediately re-use a contaminated registration exit.
                proxy=None,
                timeout=max(5, _safe_int(getattr(args, "refresh_timeout", 20) or 20, 20)),
            )
        promotion_report = merge_promotion_reports([*inline_promotion.values(), leftover_report])
        if inline_promotion and promotion_report is not None:
            safe_print(
                "[*] Promotion check (immediate, per account): "
                f"success={promotion_report['success']}/{promotion_report['total']} "
                f"trial_eligible={promotion_report['trial_eligible']}"
            )

    if getattr(args, "import_cpa", False):
        ctx.import_registered_accounts(args, import_emails)
    target_success = max(0, _safe_int(getattr(args, "target_success", 0) or 0, 0))
    reported_total = len([r for r in results if r]) if target_success > 0 else effective_count
    return build_registration_batch_summary(
        effective_count=reported_total,
        success_count=success_count,
        batch_id=batch_id,
        saved_count=saved_count,
        db_saved_count=db_saved_count,
        quality=quality,
        promotion_report=promotion_report,
        health_job_ids=health_job_ids,
        results=results,
        target_success=target_success,
    )
