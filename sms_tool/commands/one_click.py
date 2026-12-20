"""CLI boundary for one-click account commands (--one-click-sms, --one-click-scan).

``codex_oauth``/``account_scan``/``phone_reuse`` own protocol behavior; this
module only resolves targets from argparse values and orchestrates workers.
``OneClickCommandContext`` keeps the legacy CLI's replaceable hooks explicit.
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Any

from .helpers import safe_print, read_email_file, unique_emails
from ..kernel.sanitizer import account_reference, sanitize_text

logger = logging.getLogger(__name__)


def _emit_one_click_event(
    *,
    run_id: str,
    batch_id: str,
    stage: str,
    status: str = "running",
    email: str = "",
    detail: str = "",
    total: int = 0,
    account_terminal: bool = False,
    batch_terminal: bool = False,
    failure_class: str = "",
) -> None:
    """Publish desktop-only one-click progress without changing CLI output."""
    try:
        from ..desktop.ipc import emit_event

        payload = {
            "domain": "one_click_sms",
            "operation": "one_click_sms",
            "run_id": run_id,
            "batch_id": batch_id,
            "account_ref": account_reference(email),
            "stage": stage,
            "status": status,
            "detail": detail,
            "total": total,
            "account_terminal": account_terminal,
            "batch_terminal": batch_terminal,
        }
        if failure_class:
            payload["failure_class"] = str(failure_class)[:80]
        emit_event(payload)
    except (OSError, RuntimeError, TypeError, ValueError):
        # Progress is observational and must never change the OAuth outcome.
        return


def _result_persisted(result: dict[str, Any]) -> bool:
    persistence = result.get("persistence")
    if isinstance(persistence, dict):
        return bool(persistence.get("persisted", result.get("persisted", True)))
    return bool(result.get("persisted", True))


@dataclass(frozen=True)
class OneClickCommandContext:
    """Legacy CLI hooks required by one-click command orchestration."""

    load_mailbox_pool: Callable[[Any], list[Any]]
    max_reuse: Callable[[Any], int]
    mailbox_snapshot: Callable[[Any], dict[str, Any]]
    persist_failure: Callable[..., dict[str, Any]]


def _one_click_worker(
    index: int,
    email: str,
    *,
    emails: list[str],
    batch_id: str,
    args: Any,
    ctx: OneClickCommandContext,
    explicit_mailboxes: dict,
    phone_pool: Any,
    refresh_codex_oauth_session: Any,
    load_seed_session: Any,
) -> tuple[int, dict[str, Any], bool]:
    safe_print(f"\n[{index + 1}/{len(emails)}] One-click SMS: {email}")
    account_run_id = f"{batch_id}:{account_reference(email)}"
    stage = "session_load"
    try:
        _emit_one_click_event(
            run_id=account_run_id,
            batch_id=batch_id,
            stage=stage,
            email=email,
            detail="读取账号会话",
        )
        data, json_path = load_seed_session(
            email=email,
            session_file=args.session_file if len(emails) == 1 else "",
        )
        data.setdefault("email", email)
        mailbox = explicit_mailboxes.get(email.strip().lower())
        if mailbox is not None:
            data["mailbox"] = ctx.mailbox_snapshot(mailbox)
        stage = "oauth_refresh"
        _emit_one_click_event(
            run_id=account_run_id,
            batch_id=batch_id,
            stage=stage,
            email=email,
            detail="执行 OAuth 与邮箱验证码流程",
        )
        result = refresh_codex_oauth_session(
            data,
            json_path=json_path,
            proxy=args.proxy,
            timeout=args.refresh_timeout,
            force_email_otp_login=True,
            phone_pool=phone_pool,
        )
        if not isinstance(result, dict):
            raise TypeError("unexpected OAuth result")
    except Exception:
        # The remote outcome can be ambiguous after a worker exception.
        # Never expose the exception text or automatically retry this account.
        logger.warning("one-click SMS worker failed: account=%s stage=%s", account_reference(email), stage)
        result = {
            "email": email,
            "ok": False,
            "batch_status": "unknown",
            "error_code": "one_click_worker_exception",
            "error_stage": stage,
        }
        _emit_one_click_event(
            run_id=account_run_id,
            batch_id=batch_id,
            stage="unknown",
            status="unknown",
            email=email,
            detail="接码结果未知，已停止派发新账号",
            account_terminal=True,
            failure_class="internal",
        )
        return index, result, True

    persisted = _result_persisted(result)
    fatal = False
    if result.get("ok"):
        result["batch_status"] = "success"
        if persisted:
            output_line = f"[OK] {email} RT stored: {result.get('refresh_token_status', '')}"
            logger.info(
                "one-click SMS %s: RT stored (%s)", account_reference(email), result.get("refresh_token_status", "")
            )
        else:
            output_line = f"[FAIL] {email}: OAuth completed, local save failed"
            logger.warning("one-click SMS local save failed: account=%s", account_reference(email))
        safe_print(output_line)
        _emit_one_click_event(
            run_id=account_run_id,
            batch_id=batch_id,
            stage="completed" if persisted else "failed",
            status="success" if persisted else "failed",
            email=email,
            detail="RT 已保存" if persisted else "OAuth 已完成，但本地保存失败",
            account_terminal=True,
            failure_class="" if persisted else "persistence",
        )
    else:
        result["batch_status"] = "failed"
        error = sanitize_text(result.get("error") or "unknown")[:160]
        result["error"] = error
        safe_print(f"[FAIL] {email}: {error}")
        logger.warning("one-click SMS %s failed: %s", account_reference(email), error)
        try:
            result["persistence"] = ctx.persist_failure(data, json_path, email, result)
            persisted = bool(result["persistence"].get("persisted"))
        except Exception:
            fatal = True
            persisted = False
            result["persistence"] = {"persisted": False, "error_code": "failure_persistence_exception"}
            logger.warning("one-click SMS failure save failed: account=%s", account_reference(email))
        _emit_one_click_event(
            run_id=account_run_id,
            batch_id=batch_id,
            stage="failed",
            status="failed",
            email=email,
            detail=error,
            account_terminal=True,
            failure_class="persistence" if fatal else str(result.get("failure_class") or "unknown"),
        )
    result.setdefault("email", email)
    result["persisted"] = persisted
    result.pop("tokens", None)
    return index, result, fatal


def _one_click_worker_exception_slot(index: int, emails: list[str], batch_id: str) -> tuple[int, dict[str, Any], bool]:
    result = {
        "email": emails[index],
        "ok": False,
        "batch_status": "unknown",
        "error_code": "one_click_worker_exception",
    }
    _emit_one_click_event(
        run_id=f"{batch_id}:{account_reference(emails[index])}",
        batch_id=batch_id,
        stage="unknown",
        status="unknown",
        email=emails[index],
        detail="接码结果未知，已停止派发新账号",
        account_terminal=True,
        failure_class="internal",
    )
    return index, result, True


def _one_click_dispatch(
    emails: list[str],
    worker,
    workers: int,
    batch_id: str,
) -> list[dict[str, Any]]:
    # Slots are filled as workers finish, so the list is sparse until the tail of
    # this function. Typed as optional for that reason, not because a run may end
    # with a hole: the loop below fills every one of them.
    ordered: list[dict[str, Any] | None] = [None] * len(emails)
    stopped = False
    if workers <= 1:
        for index, email in enumerate(emails):
            i, result, stopped = worker(index, email)
            ordered[i] = result
            if stopped:
                break
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            next_index = 0
            pending = {}
            while next_index < min(workers, len(emails)):
                pending[executor.submit(worker, next_index, emails[next_index])] = next_index
                next_index += 1
            while pending:
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    index = pending.pop(future)
                    try:
                        i, result, fatal = future.result()
                    except Exception:
                        # Defensive fallback for failures outside the worker's
                        # own exception guard; do not lose its account slot.
                        i, result, fatal = _one_click_worker_exception_slot(index, emails, batch_id)
                    ordered[i] = result
                    stopped = stopped or fatal
                if not stopped:
                    while next_index < len(emails) and len(pending) < workers:
                        pending[executor.submit(worker, next_index, emails[next_index])] = next_index
                        next_index += 1

    for index, result in enumerate(ordered):
        if result is not None:
            continue
        email = emails[index]
        ordered[index] = {"email": email, "ok": False, "batch_status": "skipped", "error_code": "batch_stopped"}
        _emit_one_click_event(
            run_id=f"{batch_id}:{account_reference(email)}",
            batch_id=batch_id,
            stage="skipped",
            status="skipped",
            email=email,
            detail="前序异常，未执行",
            account_terminal=True,
        )
    if any(result is None for result in ordered):
        raise AssertionError("one-click dispatch left an unfilled result slot")
    return [result for result in ordered if result is not None]


def _one_click_summary(emails: list[str], results: list[dict[str, Any]]) -> dict[str, Any]:
    ok_count = sum(1 for result in results if result.get("ok"))
    failed_count = sum(1 for result in results if result.get("batch_status") == "failed")
    unknown_count = sum(1 for result in results if result.get("batch_status") == "unknown")
    skipped_count = sum(1 for result in results if result.get("batch_status") == "skipped")
    persist_failed = sum(
        1
        for result in results
        if result.get("batch_status") not in {"unknown", "skipped"} and result.get("persisted") is False
    )
    return {
        "ok": ok_count == len(emails) and not persist_failed,
        "total": len(emails),
        "attempted": len(emails) - skipped_count,
        "success": ok_count,
        "failed": failed_count,
        "unknown": unknown_count,
        "skipped": skipped_count,
        "persist_failed": persist_failed,
        "results": results,
    }


def one_click_sms(args: Any, ctx: OneClickCommandContext) -> None:
    """Refresh selected account(s) through Codex OAuth and phone SMS, then store RT."""
    from ..codex.oauth import refresh_codex_oauth_session
    from ..phone.reuse import create_phone_pool, print_phone_pool_status
    from ..session.refresh import load_seed_session

    emails = read_email_file(args.email_file)
    if args.email:
        emails = [(args.email or "").strip()]
    if not emails and args.session_file:
        seed, _ = load_seed_session(session_file=args.session_file)
        if seed.get("email"):
            emails = [str(seed.get("email") or "").strip()]
    emails = unique_emails(emails)
    if not emails:
        safe_print("[Error] --email, --email-file, or --session-file is required with --one-click-sms")
        raise SystemExit(2)

    explicit_mailboxes = {}
    if getattr(args, "chatai_mailbox_file", None) or getattr(args, "mailbox_file", None):
        explicit_mailboxes = {
            str(getattr(mailbox, "email", "") or "").strip().lower(): mailbox
            for mailbox in ctx.load_mailbox_pool(args)
            if str(getattr(mailbox, "email", "") or "").strip()
        }

    one_click_max_reuse = ctx.max_reuse(args)
    phone_pool = create_phone_pool(
        max_reuse_count=one_click_max_reuse,
        send_cooldown_seconds=args.phone_send_cooldown,
        source_override=args.phone_source,
    )
    if not phone_pool.phones:
        safe_print(
            "[Error] --one-click-sms requires a phone pool. Configure the selected provider's key, e.g. phone_reuse.smsbower.api_key / SMSBOWER_API_KEY."
        )
        raise SystemExit(2)
    phone_pool.reset_exhausted_slots()
    print_phone_pool_status(phone_pool)
    if phone_pool.total_capacity <= 0:
        safe_print(
            "[Error] --one-click-sms requires at least one available phone slot; current phone pool is exhausted."
        )
        raise SystemExit(2)

    workers = max(1, min(int(args.workers or 1), 4, len(emails)))
    batch_id = run_id = uuid.uuid4().hex
    _emit_one_click_event(
        run_id=run_id,
        batch_id=batch_id,
        stage="batch_started",
        total=len(emails),
        detail="一键接码开始",
    )
    safe_print(f"[*] One-click SMS RT refresh: {len(emails)} account(s), workers={workers}")
    logger.info("one-click SMS RT refresh started: accounts=%d workers=%d", len(emails), workers)

    def worker(index: int, email: str):
        return _one_click_worker(
            index,
            email,
            emails=emails,
            batch_id=batch_id,
            args=args,
            ctx=ctx,
            explicit_mailboxes=explicit_mailboxes,
            phone_pool=phone_pool,
            refresh_codex_oauth_session=refresh_codex_oauth_session,
            load_seed_session=load_seed_session,
        )

    results = _one_click_dispatch(emails, worker, workers, batch_id)
    summary = _one_click_summary(emails, results)
    batch_ok = bool(summary["ok"])
    logger.info("one-click SMS RT refresh finished: ok=%d/%d", summary["success"], len(emails))
    _emit_one_click_event(
        run_id=run_id,
        batch_id=batch_id,
        stage="batch_completed",
        status="completed" if batch_ok else "failed",
        detail=(
            f"完成 {summary['success']}/{len(emails)}，保存失败 {summary['persist_failed']}，"
            f"未知 {summary['unknown']}，跳过 {summary['skipped']}"
        ),
        total=len(emails),
        batch_terminal=True,
    )
    safe_print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not batch_ok:
        raise SystemExit(3)


def one_click_scan(args: Any) -> None:
    """Batch OAuth probe accounts without sending SMS."""
    from ..accounts.account_scan import scan_accounts
    from ..session.refresh import load_seed_session
    from ..storage import list_paypal_accounts

    emails = read_email_file(args.email_file)
    if args.email:
        emails = [(args.email or "").strip()]
    if not emails and args.session_file:
        seed, _ = load_seed_session(session_file=args.session_file)
        if seed.get("email"):
            emails = [str(seed.get("email") or "").strip()]
    if not emails:
        emails = [str(row.get("email") or "").strip() for row in list_paypal_accounts()]
    emails = unique_emails(emails)
    if not emails:
        safe_print("[Error] no account email was found for --one-click-scan")
        raise SystemExit(2)

    summary = scan_accounts(
        emails,
        session_file=args.session_file if len(emails) == 1 else "",
        workers=args.workers,
        proxy=args.proxy,
        timeout=args.refresh_timeout,
        quota_relogin_on_401=bool(args.quota_auto_relogin),
        relogin_mode=args.scan_relogin_mode,
        deep_probe=bool(getattr(args, "scan_deep_probe", False)),
    )
    if summary.get("failed", 0) or summary.get("persist_failed", 0):
        raise SystemExit(3)
