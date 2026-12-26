"""CLI boundary for account management commands (links, export, import, quota).

Storage/import/export domain modules own behavior; this module only translates
``argparse`` values into those domain calls.  ``AccountCommandContext`` keeps
the legacy CLI's replaceable hooks explicit so tests can keep patching
``sms_tool.cli`` symbols.
"""

from __future__ import annotations

import json
import logging
import sys
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .helpers import safe_print, read_email_file, unique_emails
from ..desktop.ipc import emit_result

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AccountCommandContext:
    """Legacy CLI hooks required by account command orchestration."""

    list_paypal_accounts: Callable[..., list[dict[str, Any]]]
    get_paypal_url: Callable[[str], str]


def import_sessions_kwargs(args: Any, *, include_workers: bool = True) -> dict[str, Any]:
    """Shared ``import_account_session(s)`` keyword arguments built from args."""
    kwargs: dict[str, Any] = {
        "export_dir": args.codex_export_dir or "",
        "refresh": not args.no_session_refresh,
        "proxy": args.proxy,
        "timeout": args.refresh_timeout,
        "cpa_api_url": args.cpa_api_url or "",
        "cpa_api_token": args.cpa_api_token or "",
        "sub2api_url": args.sub2api_url or "",
        "sub2api_token": args.sub2api_token or "",
        "sub2api_email": args.sub2api_email or "",
        "sub2api_password": args.sub2api_password or "",
        "sub2api_group": args.sub2api_group or "",
        "sub2api_group_ids": args.sub2api_group_ids or "",
        "sub2api_proxy": args.sub2api_proxy or "",
        "sub2api_proxy_id": args.sub2api_proxy_id,
        "sub2api_priority": args.sub2api_priority,
        "sub2api_concurrency": args.sub2api_concurrency,
        "sub2api_auth_mode": getattr(args, "sub2api_auth_mode", "") or "",
        "sub2api_verify_after_import": getattr(args, "sub2api_verify_after_import", None),
    }
    if include_workers:
        kwargs["workers"] = args.workers
    return kwargs


def import_registered_accounts(args: Any, emails: list[str]) -> None:
    from ..importers.targets import import_account_sessions

    emails = [str(email or "").strip() for email in emails if str(email or "").strip()]
    if not emails:
        safe_print("[!] No successful registered account to import into CPA/SUB2API")
        return
    result = import_account_sessions(args.import_target, emails, **import_sessions_kwargs(args))
    safe_print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(3)


def print_paypal_links(email: str, ctx: AccountCommandContext) -> None:
    rows = ctx.list_paypal_accounts(email=email or "")
    if not rows:
        safe_print("[*] No payment records found")
        return
    for row in rows:
        safe_print(
            json.dumps(
                {
                    "email": row.get("email", ""),
                    "payment_method": row.get("payment_method", ""),
                    "paypal_url": row.get("paypal_url", ""),
                    "paypal_status": row.get("paypal_status", ""),
                    "refresh_token_status": row.get("refresh_token_status", ""),
                    "json_path": row.get("json_path", ""),
                },
                ensure_ascii=False,
            )
        )


def open_paypal_link(email: str, ctx: AccountCommandContext) -> None:
    email = (email or "").strip()
    if not email:
        safe_print("[Error] --email is required with --open-paypal-link")
        return
    url = ctx.get_paypal_url(email)
    if not url:
        safe_print(f"[Error] no PayPal URL found for {email}")
        return
    safe_print(url)
    webbrowser.open(url)


def refresh_session(args: Any) -> None:
    from ..session.refresh import refresh_session as refresh_auth_session

    result = refresh_auth_session(
        email=args.email or "",
        session_file=args.session_file or "",
        timeout=args.refresh_timeout,
        proxy=args.proxy,
    )
    safe_print(json.dumps(result, ensure_ascii=False, indent=2))


def export_codex_json(args: Any, ctx: AccountCommandContext) -> None:
    from ..codex.export import export_codex_session, export_codex_sessions

    emails = read_email_file(args.email_file)
    if args.email:
        emails = [(args.email or "").strip()]
    if emails:
        result = export_codex_sessions(
            emails,
            export_dir=args.codex_export_dir or "",
            workers=args.workers,
            refresh=not args.no_session_refresh,
            proxy=args.proxy,
            timeout=args.refresh_timeout,
        )
    elif args.session_file:
        result = export_codex_session(
            session_file=args.session_file,
            export_dir=args.codex_export_dir or "",
            refresh=not args.no_session_refresh,
            proxy=args.proxy,
            timeout=args.refresh_timeout,
        )
    else:
        rows = [
            row
            for row in ctx.list_paypal_accounts()
            if str(row.get("paypal_status") or "").strip().lower() == "completed"
        ]
        emails = [row.get("email", "") for row in rows if row.get("email")]
        result = export_codex_sessions(
            emails,
            export_dir=args.codex_export_dir or "",
            workers=args.workers,
            refresh=not args.no_session_refresh,
            proxy=args.proxy,
            timeout=args.refresh_timeout,
        )
    safe_print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(3)


def importable_account_rows(ctx: AccountCommandContext) -> list[dict[str, Any]]:
    rows = []
    for row in ctx.list_paypal_accounts():
        email = str(row.get("email") or "").strip()
        access_token = str(row.get("access_token") or "").strip()
        if email and access_token:
            rows.append(row)
    return rows


def import_cpa(args: Any, ctx: AccountCommandContext) -> None:
    from ..importers.targets import import_account_session, import_account_sessions

    emails = read_email_file(args.email_file)
    if args.email:
        emails = [(args.email or "").strip()]
    if emails:
        result = import_account_sessions(
            args.import_target,
            emails,
            **import_sessions_kwargs(args),
        )
    elif args.session_file:
        result = import_account_session(
            args.import_target,
            session_file=args.session_file,
            **import_sessions_kwargs(args, include_workers=False),
        )
    else:
        rows = importable_account_rows(ctx)
        emails = [row.get("email", "") for row in rows if row.get("email")]
        result = import_account_sessions(
            args.import_target,
            emails,
            **import_sessions_kwargs(args),
        )
    safe_print(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(3)
    try:
        from ..importers.cpa import refresh_cpa_quota_statuses

        quota_emails = (
            emails
            if emails
            else [str(item.get("email") or "") for item in (result.get("results") or []) if isinstance(item, dict)]
        )
        if not quota_emails and isinstance(result, dict) and result.get("email"):
            quota_emails = [str(result.get("email") or "")]
        quota_result = refresh_cpa_quota_statuses(
            emails=quota_emails,
            workers=max(1, int(args.quota_workers or args.workers or 4)),
            api_url=args.cpa_api_url or "",
            api_token=args.cpa_api_token or "",
            timeout=max(5, int(args.refresh_timeout or 30)),
        )
        if quota_result.get("total", 0):
            safe_print("[*] CPA quota refreshed after import:")
            safe_print(json.dumps(quota_result, ensure_ascii=False, indent=2))
    except Exception as exc:
        safe_print(f"[*] CPA quota refresh after import skipped: {exc}")


def _safe_print_fn():
    return safe_print


def _load_recovery_batch():
    from ..accounts.recovery_batch import (
        inspect_accounts as run_account_inspection,
        refresh_local_quota_statuses,
    )

    return refresh_local_quota_statuses, run_account_inspection


def import_account_json(args: Any) -> None:
    """Import exported ``account-cpa-*.json`` file(s) into the local store.

    Offline by design: no provider is called, so the only things that can fail
    are the document (``AccountImportError``) and an individual account (which
    is reported, not raised). Exit 3 on any failure so a wrapper script can gate.
    """
    from ..accounts.account_import import DEFAULT_FILENAME_PATTERN, AccountImportError
    from ..accounts.account_import import import_account_json as run_import

    safe_print = _safe_print_fn()

    paths = [str(item).strip() for item in (getattr(args, "import_account_json", None) or []) if str(item).strip()]
    if not paths:
        safe_print("[Error] --import-account-json needs at least one file", file=sys.stderr)
        raise SystemExit(2)
    pattern = DEFAULT_FILENAME_PATTERN
    reports: list[dict[str, Any]] = []
    for path in paths:
        try:
            reports.append(run_import(path, filename_pattern=pattern))
        except AccountImportError as exc:
            reports.append({"ok": False, "source": path, "error": str(exc), "imported": 0, "skipped": [], "failed": []})
    summary = {
        "ok": all(report.get("ok") for report in reports),
        "files": len(reports),
        "total": sum(int(report.get("total") or 0) for report in reports),
        "imported": sum(int(report.get("imported") or 0) for report in reports),
        "db_saved": sum(int(report.get("db_saved") or 0) for report in reports),
        "reports": reports,
    }
    safe_print(json.dumps(summary, ensure_ascii=False, indent=2))
    if not summary["ok"]:
        raise SystemExit(3)


def check_promotion(args: Any, ctx: AccountCommandContext) -> None:
    from ..accounts.promotion_batch import refresh_promotion_statuses

    emails = read_email_file(args.email_file)
    if args.email:
        emails = [(args.email or "").strip()]
    emails = unique_emails(emails)
    if not emails:
        emails = [str(row.get("email") or "").strip() for row in ctx.list_paypal_accounts()]
    result = refresh_promotion_statuses(
        emails=emails,
        workers=max(1, int(args.quota_workers or args.workers or 4)),
        proxy=args.proxy,
        proxy_pool=getattr(args, "proxy_pool", None),
        timeout=max(5, int(args.refresh_timeout or 20)),
    )
    _print_promotion_summary(result)
    if bool(getattr(args, "desktop_ipc", False)):
        emit_result(result, enabled=True)
    else:
        safe_print(json.dumps(result, ensure_ascii=False, indent=2))
    logger.info(
        "promotion check finished: ok=%s success=%s/%s",
        bool(result.get("ok")),
        int(result.get("success") or 0),
        int(result.get("total") or 0),
    )
    if not result.get("ok"):
        raise SystemExit(3)


def refresh_cpa_quota(args: Any, ctx: AccountCommandContext) -> None:
    refresh_local_quota_statuses, _ = _load_recovery_batch()
    from ..importers.cpa import refresh_cpa_quota_statuses

    if bool(getattr(args, "mailbox_pool_repaired", False)):
        from ..mailbox.quarantine import mark_mailbox_pool_repaired

        mark_mailbox_pool_repaired()

    emails = read_email_file(args.email_file)
    if args.email:
        emails = [(args.email or "").strip()]
    emails = unique_emails(emails)
    if not emails:
        emails = [str(row.get("email") or "").strip() for row in ctx.list_paypal_accounts()]
    quota_mode = (
        "local" if getattr(args, "refresh_local_quota", False) else str(getattr(args, "quota_mode", "local") or "local")
    )
    if quota_mode == "cpa":
        result = refresh_cpa_quota_statuses(
            emails=emails,
            workers=max(1, int(args.quota_workers or args.workers or 4)),
            api_url=args.cpa_api_url or "",
            api_token=args.cpa_api_token or "",
            timeout=max(5, int(args.refresh_timeout or 30)),
        )
    else:
        from ..accounts.account_health import resolve_account_health_budgets
        from ..config import CFG

        budgets = resolve_account_health_budgets(
            CFG,
            relogin_timeout=getattr(args, "quota_relogin_timeout", None),
            batch_timeout=getattr(args, "quota_batch_timeout", None),
            account_timeout=getattr(args, "quota_account_timeout", None),
        )
        result = refresh_local_quota_statuses(
            emails=emails,
            workers=max(1, int(args.quota_workers or args.workers or 4)),
            proxy=args.proxy,
            proxy_pool=getattr(args, "proxy_pool", None),
            timeout=max(5, int(args.refresh_timeout or 30)),
            relogin_on_401=bool(getattr(args, "quota_auto_relogin", False)),
            relogin_timeout=budgets["relogin_timeout"],
            relogin_mode=str(getattr(args, "scan_relogin_mode", "auto") or "auto"),
            batch_timeout=budgets["batch_timeout"],
            account_timeout=budgets["account_timeout"],
        )
        fallback_emails = [
            item.get("email")
            for item in result.get("results", [])
            if not item.get("ok")
            and str((item.get("probe") or {}).get("status") or "").strip().lower() != "account_deactivated"
            and not bool((item.get("relogin") if isinstance(item.get("relogin"), dict) else {}).get("terminal"))
            and "account_deactivated"
            not in str(
                (item.get("relogin") if isinstance(item.get("relogin"), dict) else {}).get("error") or ""
            ).lower()
        ]
        if quota_mode == "auto" and fallback_emails:
            fallback = refresh_cpa_quota_statuses(
                emails=fallback_emails,
                workers=max(1, int(args.quota_workers or args.workers or 4)),
                api_url=args.cpa_api_url or "",
                api_token=args.cpa_api_token or "",
                timeout=max(5, int(args.refresh_timeout or 30)),
            )
            result["fallback_cpa"] = fallback
            result["ok"] = bool(fallback.get("ok"))

    emit_result(result, enabled=bool(getattr(args, "desktop_ipc", False)))
    _print_quota_summary(result)
    if not result.get("ok"):
        raise SystemExit(3)


def inspect_accounts(args: Any, ctx: AccountCommandContext) -> None:
    """One-click lightweight inspection: offline JWT triage + targeted recovery + promotion refresh."""
    _, run_account_inspection = _load_recovery_batch()
    emails = read_email_file(args.email_file)
    if args.email:
        emails = [(args.email or "").strip()]
    emails = unique_emails(emails)
    if not emails:
        emails = [str(row.get("email") or "").strip() for row in ctx.list_paypal_accounts()]
    relogin_on_401 = True
    result = run_account_inspection(
        emails=emails,
        workers=max(1, int(args.quota_workers or args.workers or 4)),
        proxy=args.proxy,
        proxy_pool=getattr(args, "proxy_pool", None),
        timeout=max(5, int(args.refresh_timeout or 30)),
        skew_seconds=max(0, int(getattr(args, "inspect_skew_seconds", 300) or 0)),
        relogin_on_401=relogin_on_401,
        relogin_timeout=getattr(args, "quota_relogin_timeout", None),
        relogin_mode=str(getattr(args, "scan_relogin_mode", "auto") or "auto"),
        batch_timeout=getattr(args, "quota_batch_timeout", None),
        account_timeout=getattr(args, "quota_account_timeout", None),
        refresh_promotion=not bool(getattr(args, "inspect_no_promotion", False)),
    )
    _print_inspection_summary(result)
    if bool(getattr(args, "desktop_ipc", False)):
        emit_result(result, enabled=True)
    else:
        _safe_print_fn()(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(3)


def _print_inspection_summary(result: dict[str, Any]) -> None:
    safe_print = _safe_print_fn()
    total = int(result.get("total") or 0)
    skipped_valid = int(result.get("skipped_valid") or 0)
    skipped_deactivated = int(result.get("skipped_deactivated") or 0)
    inspected = int(result.get("inspected") or 0)
    recovered = int(result.get("recovered") or 0)
    failed = int(result.get("failed") or 0)
    safe_print(
        f"[*] 轻量巡检完成：共 {total} 个账号，跳过有效 {skipped_valid}，跳过掉号 {skipped_deactivated}，"
        f"实测 {inspected}（恢复 {recovered} / 失败 {failed}）"
    )
    logger.info(
        "lightweight account inspection finished: total=%s skipped_valid=%s skipped_deactivated=%s inspected=%s recovered=%s failed=%s",
        total,
        skipped_valid,
        skipped_deactivated,
        inspected,
        recovered,
        failed,
    )


def _print_promotion_summary(result):
    """Staged operator lines for 账号优惠检测: one summary + failures only.

    Mirror of :func:`_print_quota_summary`. Without it the promotion check
    printed nothing between the task-start line and the folded result envelope,
    because every per-account detail lived only in the structured payload.
    """
    _raw_results: object = result.get("results")
    results: list = _raw_results if isinstance(_raw_results, list) else []
    rows = [item for item in results if isinstance(item, dict)]
    ok = sum(1 for item in rows if item.get("ok"))
    team_eligible = int(result.get("team_trial_eligible") or 0)
    if not team_eligible:
        team_eligible = sum(
            1
            for item in rows
            if bool(item.get("team_trial_eligible"))
            or (isinstance(item.get("probe"), dict) and bool(item["probe"].get("team_trial_eligible")))
        )
    team_suffix = f"，Team 5席试用 {team_eligible}" if team_eligible else ""
    safe_print(f"[*] 优惠检测完成：共 {len(rows)} 个账号，检测成功 {ok}，失败 {len(rows) - ok}{team_suffix}")
    logger.info("promotion check finished: ok=%s/%s team_trial_eligible=%s", ok, len(rows), team_eligible)
    for item in rows:
        if item.get("ok"):
            continue
        email = str(item.get("email") or "").strip()
        _raw_probe: object = item.get("probe")
        probe: dict = _raw_probe if isinstance(_raw_probe, dict) else {}
        raw_reason = str(item.get("promotion_status") or probe.get("error") or item.get("error") or "failed")
        sys.stdout.write(f"[!] {email}: {_probe_reason_label(raw_reason)}\n")
        logger.warning("promotion check failed for %s: %s", email, raw_reason)


def _print_quota_summary(result):
    """One staged summary line plus per-account failures for the log panel.

    The machine-readable result already went out through ``emit_result``;
    stdout only needs the operator story, not the full JSON dump.
    """
    _raw_results: object = result.get("results")
    results: list = _raw_results if isinstance(_raw_results, list) else []
    rows = [item for item in results if isinstance(item, dict)]
    ok = sum(1 for item in rows if item.get("ok"))
    deactivated = sum(
        1
        for item in rows
        if str((item.get("probe") or {}).get("status") or "").strip().lower() == "account_deactivated"
    )
    other_failed = len(rows) - ok - deactivated
    safe_print(f"[*] 测活完成：共 {len(rows)} 个账号，正常 {ok}，掉号 {deactivated}，其他失败 {other_failed}")
    logger.info("liveness check finished: ok=%s/%s deactivated=%s", ok, len(rows), deactivated)
    for item in rows:
        email = str(item.get("email") or "").strip()
        _raw_relogin: object = item.get("relogin")
        relogin: dict = _raw_relogin if isinstance(_raw_relogin, dict) else {}
        if item.get("ok"):
            # A silent 401 -> relogin -> 200 recovery is otherwise invisible in
            # the panel; surface it so operators know the token rotated.
            if relogin.get("ok"):
                safe_print(f"[+] {email}: 重登成功，令牌已刷新")
                logger.info("liveness relogin recovered %s", email)
            continue
        _raw_probe: object = item.get("probe")
        probe: dict = _raw_probe if isinstance(_raw_probe, dict) else {}
        raw_reason = str(
            probe.get("status") or probe.get("error") or relogin.get("error") or item.get("error") or "failed"
        )
        reason = _probe_reason_label(raw_reason)
        note = _relogin_panel_note(relogin)
        dropped = "（已标记掉号：令牌吊销且无可恢复凭据）" if str(probe.get("dropped") or "") == "token_revoked" else ""
        line = f"{reason}{note}{dropped}"
        safe_print(f"[!] {email}: {line}")
        logger.warning("liveness check failed for %s: %s", email, line)


# Ordered longest-prefix-first: "curl: (28) ..." must win over a bare
# "timed out" so the operator sees 网络超时 and not a raw curl string.
_PROBE_REASON_LABELS = (
    ("account_deactivated", "账号已注销"),
    ("account_deatived", "账号已注销"),
    # 优惠检测 already hands us a Chinese badge (AT失效 / 缺少AT / 检测失败);
    # match those before the English needles so they do not fall through to the
    # "检测失败（...）" tail.
    ("at失效", "AT 失效（HTTP 401）"),
    ("缺少at", "缺少 Access Token"),
    ("检测失败", "检测失败"),
    ("token_invalid", "AT 失效（HTTP 401）"),
    ("health_timeout", "探测超时"),
    ("scan_failed", "探测失败"),
    ("scan_cancelled", "扫描已取消"),
    ("mailbox_transport", "邮箱链路失败"),
    ("mailbox_auth_invalid", "邮箱授权失效"),
    ("mailbox_pool_repair_required", "邮箱池熔断中"),
    ("remotedisconnected", "连接被远端断开"),
    ("proxyerror", "代理连接失败"),
    ("curl: (28)", "网络超时"),
    ("curl: (7)", "无法连接代理"),
    ("curl: (35)", "TLS 握手失败"),
    ("curl: (56)", "连接被中断"),
    ("timed out", "网络超时"),
    ("timeout", "网络超时"),
    ("unauthorized", "AT 失效（HTTP 401）"),
    ("401", "AT 失效（HTTP 401）"),
)


def _probe_reason_label(reason: str) -> str:
    """Chinese operator label for a raw probe/relogin reason string.

    The raw values (``token_invalid``, ``curl: (28) timed out``, ...) used to be
    printed verbatim, which is what filled the panel with English noise. The
    structured result dialog still carries the untranslated value, so nothing
    is lost for diagnosis.
    """
    text = str(reason or "").strip()
    if not text:
        return "检测失败"
    lowered = text.lower()
    for needle, label in _PROBE_REASON_LABELS:
        if needle in lowered:
            return label
    if lowered.startswith("http "):
        return f"HTTP {text.split()[1]}" if len(text.split()) > 1 else text
    # Unknown reasons keep a short raw tail; truncating avoids dumping a
    # Cloudflare HTML page into the panel.
    return f"检测失败（{text[:60]}）"


def _relogin_panel_note(relogin: dict) -> str:
    """Chinese operator note for a failed/skipped relogin on a 401 probe.

    Without this the relogin gate result only exists inside the structured
    result popup, which made a globally breaker-disabled recovery look like an
    unexplained mass token_invalid.
    """
    if not relogin or relogin.get("ok"):
        return ""
    error = str(relogin.get("error") or "")
    mode = str(relogin.get("mode") or "")
    if relogin.get("terminal") or "account_deactivated" in error:
        return " → 重登确认账号已注销，已标记掉号"
    if error == "mailbox_pool_repair_required" or mode == "disabled":
        return " → 重登未执行：邮箱池熔断中（修复后用 --mailbox-pool-repaired 确认）"
    if mode == "cooldown" or "cooldown" in error:
        return " → 重登跳过：冷却中"
    if mode == "concurrency_limited":
        return " → 重登跳过：并发槽已满"
    if error:
        return f" → 重登失败：{error[:80]}"
    return " → 重登未完成"


def quota_usage(args: Any) -> None:
    """Fetch wham/usage 5h/7d quota for a single account and return structured JSON."""
    from ..accounts.account_liveness import probe_account_liveness
    from ..storage import get_account_payload

    email = (getattr(args, "email", None) or "").strip()
    if not email:
        safe_print(json.dumps({"ok": False, "error": "missing --email"}))
        raise SystemExit(1)

    # The probe needs the merged payload, not the bare row: ``identity_context``
    # (fingerprint key, device id, proxy affinity, browser identity) lives inside
    # ``raw_json`` and has no column. A bare ``get_account_record`` therefore made
    # this single-row 测活 probe with a default fingerprint and no affinity, so it
    # disagreed with the batch scan about the same account and ate Cloudflare 401s.
    account = get_account_payload(email)
    if not account:
        safe_print(json.dumps({"ok": False, "error": "account_not_found", "email": email}))
        raise SystemExit(1)

    proxy = getattr(args, "proxy", None) or None
    timeout = max(5, int(getattr(args, "refresh_timeout", None) or 30))
    probe = probe_account_liveness(account, proxy=proxy, timeout=timeout)
    result = {
        "ok": probe.get("ok", False),
        "email": email,
        "status": probe.get("status", "unknown"),
        "quota_status": probe.get("quota_status", ""),
        "wham_usage": probe.get("wham_usage"),
        "status_code": probe.get("status_code"),
        "error": probe.get("error", ""),
    }

    emit_result(result, enabled=bool(getattr(args, "desktop_ipc", False)))
    if not result["ok"]:
        raise SystemExit(3)


def convert_session_json(args: Any) -> None:
    from ..session.converter import convert_json_file

    result = convert_json_file(args.convert_session_json, fmt=args.convert_format)
    output_text = result.get("outputText") or ""
    if args.convert_output:
        target = Path(args.convert_output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(output_text, encoding="utf-8")
        safe_print(
            json.dumps(
                {
                    "ok": bool(result.get("converted")),
                    "format": args.convert_format,
                    "converted": len(result.get("converted") or []),
                    "skipped": result.get("skipped") or [],
                    "output": str(target),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        safe_print(output_text)
        if result.get("skipped"):
            safe_print(json.dumps({"skipped": result.get("skipped")}, ensure_ascii=False, indent=2), file=sys.stderr)
    if not result.get("converted"):
        raise SystemExit(3)
