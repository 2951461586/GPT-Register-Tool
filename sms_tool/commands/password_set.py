"""CLI adapter for the protocol batch password-setting workflow."""

from __future__ import annotations

from typing import Any

from .helpers import read_email_file, unique_emails


def run_set_password(args: Any, *, load_accounts, password_batch, request_type, emit_result) -> None:
    emails = read_email_file(args.email_file)
    if args.email:
        emails.insert(0, args.email)
    emails = unique_emails(emails)
    accounts = load_accounts(emails)
    if emails and len(accounts) != len(emails):
        found = {str(item.get("email") or "").strip().lower() for item in accounts}
        missing = [email for email in emails if email.strip().lower() not in found]
        payload = {"ok": False, "total": len(emails), "error": "account_not_found", "missing": missing}
        emit_result(payload, enabled=bool(args.desktop_ipc))
        raise SystemExit(3)
    if not accounts:
        raise SystemExit("--set-password requires --email or --email-file")

    request = request_type(
        workers=args.set_password_workers or args.workers,
        force=bool(getattr(args, "set_password_force", False)),
        timeout=int(getattr(args, "set_password_timeout", 180) or 180),
        otp_timeout=int(getattr(args, "set_password_otp_timeout", 300) or 300),
        proxy=args.proxy,
    )
    try:
        result = password_batch(accounts, request)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError) as exc:
        result = {
            "ok": False,
            "total": len(accounts),
            "success": 0,
            "failed": len(accounts),
            "skipped": 0,
            "error": str(exc)[:300],
            "results": [],
        }
    emit_result(result, enabled=bool(args.desktop_ipc))
    if not result.get("ok"):
        raise SystemExit(3)
