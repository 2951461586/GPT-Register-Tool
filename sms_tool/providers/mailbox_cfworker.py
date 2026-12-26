import argparse
import time

from ..mailbox_vocab.mail_otp import email_otp_candidate, message_id
from ..mailbox_vocab.types import MailboxAccount
from .cfworker_client import CFWorkerMailboxClient

#: Lets the admin token be supplied by the environment. It matters because this
#: token was historically the same string as `cpa_mode.api_token` and
#: `sub2api.password`, so rotating it meant three services had to be ready at
#: once. See docs/current/security-incident-response.md.
ADMIN_TOKEN_ENV = "CFWORKER_ADMIN_TOKEN"


def _cfworker_cfg(email_cfg):
    # Function-local: a module-level `..kernel` import would add a cross-directory
    # edge, which `scripts/import_layer_ratchet.py` freezes.
    from ..kernel.env_loader import secret_or_env

    _raw_nested: object = email_cfg.get("cfworker")
    nested: dict = _raw_nested if isinstance(_raw_nested, dict) else {}
    return {
        "worker_url": str(nested.get("worker_url") or email_cfg.get("cfworker_url") or "").strip(),
        "domain": str(nested.get("domain") or email_cfg.get("cfworker_domain") or "liziai.cloud").strip().lstrip("@"),
        "admin_token": secret_or_env(
            nested.get("admin_token") or email_cfg.get("cfworker_admin_token"), ADMIN_TOKEN_ENV
        ),
        "cf_api_token": str(nested.get("cf_api_token") or email_cfg.get("cfworker_api_token") or "").strip(),
    }


def _cfworker_client(email_cfg, proxy=None):
    cfg = _cfworker_cfg(email_cfg)
    _raw_nested: object = email_cfg.get("cfworker")
    nested: dict = _raw_nested if isinstance(_raw_nested, dict) else {}
    try:
        timeout = max(5, int(nested.get("timeout") or email_cfg.get("cfworker_timeout_seconds") or 30))
    except (TypeError, ValueError):
        timeout = 30
    return CFWorkerMailboxClient(
        cfg["worker_url"],
        admin_token=cfg["admin_token"],
        cf_api_token=cfg["cf_api_token"],
        timeout=timeout,
        proxy=proxy,
    )


def _cfworker_otp_settle_seconds(email_cfg):
    try:
        return max(0.0, float(email_cfg.get("cfworker_otp_settle_seconds", 3)))
    except Exception:
        return 3.0


def _cfworker_poll_proxy_enabled(email_cfg):
    value = email_cfg.get("cfworker_poll_proxy", True)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _cfworker_direct_fallback_enabled(email_cfg):
    value = email_cfg.get("cfworker_direct_fallback", False)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _create_cfworker_mailboxes(args=None, email_cfg=None, client_func=None):
    args = args or argparse.Namespace()
    email_cfg = email_cfg or {}
    cfg = _cfworker_cfg(email_cfg)
    domain = str(getattr(args, "cfworker_domain", None) or cfg["domain"] or "liziai.cloud").strip().lstrip("@").lower()
    quantity = max(1, int(getattr(args, "count", None) or 1))
    print(f"[*] CFWorker mailbox batch: domain={domain} quantity={quantity}")
    client = (client_func or (lambda proxy=None: _cfworker_client(email_cfg, proxy=proxy)))(
        proxy=getattr(args, "proxy", None)
    )
    emails = client.create_mailboxes(count=quantity, domain=domain)
    accounts = [
        MailboxAccount(
            email=email,
            source=cfg["worker_url"],
            provider="cfworker",
        )
        for email in emails
    ]
    for account in accounts:
        print(f"[*] CFWorker mailbox: {account.email}")
    return accounts


def _fetch_cfworker_messages(mailbox, limit=25, proxy=None, email_cfg=None, client_func=None):
    email_cfg = email_cfg or {}
    client_func = client_func or (lambda proxy=None: _cfworker_client(email_cfg, proxy=proxy))
    if not _cfworker_poll_proxy_enabled(email_cfg):
        return client_func(proxy=None).fetch_messages(mailbox.email, limit=limit)
    try:
        return client_func(proxy=proxy).fetch_messages(mailbox.email, limit=limit)
    except Exception as exc:
        if not proxy or not _cfworker_direct_fallback_enabled(email_cfg):
            raise
        print(f"[cfworker proxy poll error: {exc}; retrying direct]")
        return client_func(proxy=None).fetch_messages(mailbox.email, limit=limit)


def _latest_cfworker_otp_candidate(
    mailbox,
    keyword="",
    issued_after_unix=0,
    seen_message_id="",
    proxy=None,
    fetch_messages_func=None,
    excluded_otps=None,
    limit=8,
):
    fetch_messages_func = fetch_messages_func or (lambda mb, **kwargs: [])
    excluded_otps = {str(value or "").strip() for value in (excluded_otps or ())}
    # OTP polling only needs the newest handful of messages. Asking the bridge
    # for the historical default of 25 makes every poll pay for stale bodies.
    for msg in fetch_messages_func(mailbox, proxy=proxy, limit=max(1, min(int(limit or 8), 25))):
        candidate = email_otp_candidate(mailbox, msg, keyword=keyword, issued_after_unix=issued_after_unix)
        if seen_message_id and message_id(msg) == seen_message_id:
            received_ts = int((candidate or {}).get("received_ts") or 0)
            if not issued_after_unix or not received_ts or received_ts < issued_after_unix:
                continue
        if candidate and candidate.get("otp") not in excluded_otps:
            return candidate
    return None


def _poll_cfworker_otp(
    mailbox,
    subject_keyword="",
    timeout=300,
    issued_after_unix=0,
    proxy=None,
    email_cfg=None,
    otp_poll_interval_func=None,
    fetch_messages_func=None,
    excluded_otps=None,
    **kwargs,
):
    keyword = (subject_keyword or "").lower()
    seen_message_id = getattr(mailbox, "seen_message_id", "")
    # Cache one fetch briefly inside this poll attempt. It absorbs the settle
    # confirmation read without hiding a genuinely newer message for long.
    cached = {"at": 0.0, "candidate": None}

    def _fetch_candidate():
        now = time.monotonic()
        cache_window = 0.4 if _cfworker_otp_settle_seconds(email_cfg or {}) >= 1.0 else 0.0
        if cache_window and now - cached["at"] < cache_window:
            return cached["candidate"]
        candidate = _latest_cfworker_otp_candidate(
            mailbox,
            keyword=keyword,
            issued_after_unix=issued_after_unix,
            seen_message_id=seen_message_id,
            proxy=proxy,
            fetch_messages_func=fetch_messages_func,
            excluded_otps=excluded_otps,
            limit=8,
        )
        cached["at"] = now
        cached["candidate"] = candidate
        return candidate

    def _is_newer(a, b):
        return (a or {}).get("id") != (b or {}).get("id") and a is not None

    from ..mailbox.poll import _poll_otp_with_settle

    return _poll_otp_with_settle(
        _fetch_candidate,
        timeout=timeout,
        interval=(otp_poll_interval_func or (lambda: 2.0))(),
        settle_seconds=_cfworker_otp_settle_seconds(email_cfg or {}),
        log_prefix="mailbox poll",
        is_newer=_is_newer,
        progressive=True,
    )
