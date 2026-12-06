"""Mailbox facade: provider registration, proxy resolution, OTP polling.

This is the entry point the registration flow uses to obtain a mailbox account
(``ensure_mailbox_account``) and to read its OTP (``poll_email_otp`` /
``_poll_cfworker_otp``). It aggregates every backend behind one shape so the
workflow never branches on which provider it is talking to.

Layout, which is the result of two earlier splits:

* providers themselves live under ``sms_tool/providers/`` and are wired in by
  ``_register_mailbox_strategies``;
* ``MailboxAccount`` lives in ``mailbox_types``, token/password file parsing in
  ``mailbox_parsers``, quarantine bookkeeping in ``mailbox_quarantine``.

Public surface (2026-10-21). The functions other modules are allowed to use are
public, not ``_``-prefixed: ``poll_email_otp``, ``fetch_mailbox_messages``,
``fetch_mailbox_messages_local``, ``latest_email_otp_candidate``,
``load_mailbox_pool``, ``mailbox_from_config``, ``mailbox_email_config``,
``mailbox_proxy_candidates``, ``resolve_mailbox_proxy``, ``ensure_mailbox_account``,
``snapshot_mailbox_message``, ``provider_otp_issued_after``, ``remail_enabled``,
``otp_poll_interval``, ``email_otp_settle_seconds``. A ``_``-prefixed name is
now internal by contract, and ``scripts/mailbox_private_import_ratchet.py``
fails on any new private import from this module (its baseline is 0).

Two traps worth knowing before editing:

* ``CFG`` below is a **deprecated monkeypatch hook** deliberately left as
  ``None``. Production composition injects runtime config through
  ``MailboxService``; do not start reading configuration from this module.
* Provider-specific config accessors (``_gmail_cfg``, ``_cfworker_cfg``,
  ``_outlook_imap_*``, ...) are read through ``_config_data`` on every call
  rather than cached at import, so a caller's patch or runtime-config scope
  still applies. Hoisting them to module constants would silently freeze them.

"""

import argparse
import logging
import os
from collections.abc import Mapping

from curl_cffi import requests as curl_requests

from ..config import ConfigInput, current_config_data, resolve_runtime_config
from ..kernel.paths import resolve_config_file
from ..providers import outlook_imap_client
from ..providers import mailbox_gmail
from .mail_otp import (
    _requires_openai_sender_filter,
    candidate_is_newer as candidate_is_newer,
    email_otp_candidate as _email_otp_candidate,
    extract_otp_from_text,
    message_id as _message_id,
    message_received_ts as _message_received_ts,
    pick_latest_otp_candidate,
)

_ORIG_EMAIL_OTP_CANDIDATE = _email_otp_candidate
_ORIG_MESSAGE_ID = _message_id

_extract_otp_from_text = extract_otp_from_text
from ..providers import mailbox_cfworker
from .types import MailboxAccount
from .parsers import (
    _parse_mailbox_token_file,
    _parse_chatai_mailbox_file,
)
from ..providers import mailbox_remail
from ..providers import mailbox_graph
from ..providers.mailbox_graph import MailboxTokenExpiredError
from ..providers.mailbox_graph import MailboxAuthInvalidError
from .errors import MailboxEndpointUnavailableError
from .quarantine import filter_quarantined_mailboxes, prune_quarantine_against_pool
from ..providers import mailbox_icloud_url
from ..providers import mailbox_smailr
from . import strategies as mailbox_strategies
from typing import Any

_LOGGER = logging.getLogger(__name__)

# MailboxAccount and parsers moved to mailbox_types/mailbox_parsers.
# Deprecated monkeypatch hook for older integrations. Production composition
# injects RuntimeConfig through MailboxService and leaves this as None.
CFG = None


def _config_data(runtime_config: ConfigInput = None) -> Mapping[str, object]:
    if runtime_config is not None:
        return resolve_runtime_config(runtime_config).data
    if isinstance(CFG, Mapping):
        return CFG
    return current_config_data()


def mailbox_email_config(runtime_config: ConfigInput = None):
    value = _config_data(runtime_config).get("email_registration", {})
    return value if isinstance(value, Mapping) else {}


# ── Provider strategy registrations ──────────────────────────────────────────
# Register each provider's message-fetcher and OTP-poller. Providers are tried
# in registration order; the Graph API fallback (last) handles everything else.


def _register_mailbox_strategies():
    """Register provider-specific message fetchers and OTP pollers."""

    # cfworker
    mailbox_strategies.register_message_fetcher(
        "cfworker",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "cfworker",
        lambda mb, *, limit, proxy, email_cfg, **kw: mailbox_cfworker._fetch_cfworker_messages(
            mb,
            limit=limit,
            proxy=proxy,
            email_cfg=email_cfg,
            client_func=_cfworker_client,
        ),
    )
    mailbox_strategies.register_otp_poller(
        "cfworker",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "cfworker",
        lambda mb, **kw: _poll_cfworker_otp(mb, **kw),
    )
    mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.register_credentials(
        "cfworker",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "cfworker",
        lambda mb, cfg: bool(getattr(mb, "email", "")),
    )

    # remail
    mailbox_strategies.register_message_fetcher(
        "remail",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "remail",
        lambda mb, *, limit, proxy, include_body, **kw: mailbox_remail._fetch_remail_messages(
            mb,
            limit=limit,
            proxy=proxy,
            include_body=include_body,
        ),
    )
    mailbox_strategies.register_otp_poller(
        "remail",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "remail",
        lambda mb, *, subject_keyword, timeout, issued_after_unix, proxy, excluded_otps, **kw: (
            mailbox_remail._poll_remail_otp(
                mb,
                subject_keyword=subject_keyword,
                timeout=timeout,
                issued_after_unix=issued_after_unix,
                proxy=proxy,
                excluded_otps=excluded_otps,
                poll_interval=None,
                proxy_candidates=kw.get("proxy_candidates"),
            )
        ),
    )
    mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.register_credentials(
        "remail",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "remail",
        lambda mb, cfg: bool(getattr(mb, "token", "") and getattr(mb, "email", "")),
    )

    # smailr
    mailbox_strategies.register_message_fetcher(
        "smailr",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "smailr",
        lambda mb, *, limit, proxy, **kw: mailbox_smailr._fetch_smailr_messages(
            mb,
            limit=limit,
            proxy=proxy,
        ),
    )
    mailbox_strategies.register_otp_poller(
        "smailr",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "smailr" and bool(getattr(mb, "token", "")),
        lambda mb, *, subject_keyword, timeout, issued_after_unix, proxy, excluded_otps, **kw: (
            mailbox_smailr._poll_smailr_otp(
                mb,
                subject_keyword=subject_keyword,
                timeout=timeout,
                issued_after_unix=issued_after_unix,
                proxy=proxy,
                excluded_otps=excluded_otps,
            )
        ),
    )
    mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.register_credentials(
        "smailr",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == "smailr",
        lambda mb, cfg: bool(getattr(mb, "token", "") and getattr(mb, "email", "")),
    )

    # iCloud URL
    mailbox_strategies.register_message_fetcher(
        "icloud",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == mailbox_icloud_url.PROVIDER,
        lambda mb, *, limit, proxy, **kw: mailbox_icloud_url.fetch_icloud_url_messages(
            mb,
            limit=limit,
            proxy=proxy,
        ),
    )
    mailbox_strategies.register_otp_poller(
        "icloud",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == mailbox_icloud_url.PROVIDER,
        mailbox_strategies._icloud_poll_otp,
    )
    mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.register_credentials(
        "icloud",
        lambda mb, cfg: str(getattr(mb, "provider", "") or "") == mailbox_icloud_url.PROVIDER,
        lambda mb, cfg: bool(getattr(mb, "token", "") and getattr(mb, "email", "")),
    )

    # Gmail
    def _gmail_matcher(mb, cfg):
        return mailbox_gmail.is_gmail_mailbox(mb) and _gmail_imap_enabled()

    def _gmail_fetch(mb, *, limit, proxy, **kw):
        return mailbox_gmail.fetch_gmail_imap_messages(
            mb,
            token_fetcher=lambda scope: _gmail_oauth_refresh(mb, proxy=proxy, scope_override=scope),
            folders=_gmail_imap_folders(),
            limit=limit,
            host=_gmail_imap_host(),
            port=_gmail_imap_port(),
            proxy=proxy,
        )

    mailbox_strategies.register_message_fetcher("gmail", _gmail_matcher, _gmail_fetch)
    mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.register_credentials(
        "gmail",
        lambda mb, cfg: mailbox_gmail.is_gmail_mailbox(mb),
        lambda mb, cfg: mailbox_gmail.mailbox_has_credentials(mb, _gmail_cfg()),
    )

    # Graph is registered once, in mailbox_strategies, with fallback=True. It
    # used to be re-registered here so that it sorted last - which is exactly
    # the coupling `fallback` removes: a new provider no longer has to be
    # followed by a re-registration of the catch-all.


# Compose once, then freeze so workflows cannot mutate provider resolution.
_register_mailbox_strategies()
mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.freeze()


def remail_enabled():
    return mailbox_remail.remail_enabled()


def _gmail_cfg():
    email_cfg = mailbox_email_config()
    _raw_gmail_cfg: object = email_cfg.get("gmail")
    gmail_cfg: dict = _raw_gmail_cfg if isinstance(_raw_gmail_cfg, dict) else {}
    return gmail_cfg


def _bool_like(value, default=False):
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _gmail_enabled():
    cfg = _gmail_cfg()
    if "enabled" in cfg:
        return _bool_like(cfg.get("enabled"), False)
    return bool(str(cfg.get("email") or "").strip())


def otp_poll_interval():
    try:
        return max(1.0, float(mailbox_email_config().get("otp_poll_interval", 2)))
    except Exception:
        return 2.0


# moved _normalize_mailbox_email to dedicated mailbox module.


def _cfworker_cfg():
    return mailbox_cfworker._cfworker_cfg(mailbox_email_config())


def _cfworker_client(proxy=None):
    return mailbox_cfworker._cfworker_client(mailbox_email_config(), proxy=proxy)


def _normalize_mailbox_proxy(value):
    proxy = str(value or "").strip()
    if not proxy:
        return ""
    if "://" not in proxy:
        proxy = "http://" + proxy
    return proxy


def _coerce_int(value, default: int = 0) -> int:
    """``int(value or 0)`` with a tolerant fallback (same contract as geo/proxy_state)."""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return default


def _configured_mailbox_proxy(runtime_config: ConfigInput = None):
    config = _config_data(runtime_config)
    email_cfg = mailbox_email_config(runtime_config)
    proxy_value = config.get("proxy")
    _raw_proxy_cfg: object = proxy_value
    proxy_cfg: Mapping = _raw_proxy_cfg if isinstance(_raw_proxy_cfg, Mapping) else {}
    return _normalize_mailbox_proxy(
        config.get("mailbox_proxy")
        or email_cfg.get("mailbox_proxy")
        or proxy_cfg.get("mailbox_proxy")
        or proxy_cfg.get("mailbox")
    )


def resolve_mailbox_proxy(proxy=None, runtime_config: ConfigInput = None):
    return _configured_mailbox_proxy(runtime_config) or _normalize_mailbox_proxy(proxy)


def mailbox_proxy_candidates(proxy=None, runtime_config: ConfigInput = None):
    """Build ordered mailbox routes with the operation proxy as a failover.

    The mailbox proxy remains authoritative for normal traffic.  When it
    drops an upstream connection, provider pollers may move to the operation
    proxy instead of retrying the same dead local route for the full OTP wait.
    """
    config = _config_data(runtime_config)
    email_cfg = mailbox_email_config(runtime_config)
    _raw_proxy_cfg: object = config.get("proxy")
    proxy_cfg: Mapping = _raw_proxy_cfg if isinstance(_raw_proxy_cfg, Mapping) else {}
    values = []
    # Optional canonical lane (``proxy.lanes.mailbox``) is authoritative when
    # present; absent, the legacy mailbox keys below are used unchanged.
    from ..proxy.routing import canonical_lane_pool, legacy_mailbox_proxy_candidates

    canonical = canonical_lane_pool(config, "mailbox")
    if canonical:
        values = list(canonical)
        fallback_enabled = email_cfg.get("mailbox_proxy_fallback_to_operation_proxy", True)
        if isinstance(fallback_enabled, str):
            fallback_enabled = fallback_enabled.strip().lower() not in {"0", "false", "no", "off"}
        if fallback_enabled:
            operation = _normalize_mailbox_proxy(proxy)
            if operation and operation not in values:
                values.append(operation)
        return values
    values = legacy_mailbox_proxy_candidates(config, operation_proxy=proxy)
    return values or [_normalize_mailbox_proxy(proxy)]


def provider_otp_issued_after(mailbox, issued_after_unix, runtime_config: ConfigInput = None):
    issued_after_unix = _coerce_int(issued_after_unix)
    provider = str(getattr(mailbox, "provider", "") or "").strip().lower()
    defaults = {
        "remail": 90,
        "smailr": 10,
        "cfworker": 10,
        mailbox_icloud_url.PROVIDER: 90,
    }
    if provider not in defaults:
        return issued_after_unix
    try:
        grace = int(
            mailbox_email_config(runtime_config).get(f"{provider}_otp_issued_after_grace_seconds", defaults[provider])
        )
    except (TypeError, ValueError):
        grace = defaults[provider]
    return max(0, issued_after_unix - min(max(0, grace), 300))


def snapshot_mailbox_message(mailbox, proxy=None):
    """Record the pre-OTP baseline: every message id visible *right now*.

    Everything this marks as seen is permanently skipped by
    ``latest_email_otp_candidate``, so the **call site** matters more than the
    implementation -- it must run before anything can send an OTP.  See
    ``RegistrationEmailWorkflow._bootstrap`` for the protocol lane and
    ``browser_flow.orchestrator`` for the browser lane.
    """
    provider = getattr(mailbox, "provider", "")
    if provider not in {"cfworker", "remail", mailbox_icloud_url.PROVIDER}:
        # gmail/graph/outlook have no cheap "list ids" call on this path, so
        # their poll relies on ``issued_after_unix`` alone.  Log it once per
        # attempt so a timeout on those providers is not misread as a
        # snapshot-timing bug.
        _LOGGER.info(
            "Mailbox baseline snapshot provider=%s result=skipped reason=unsupported",
            provider or "unknown",
            extra={
                "event": "mailbox_baseline_snapshot",
                "provider": provider,
                "result": "skipped",
                "seen_id_count": 0,
            },
        )
        return ""
    try:
        if provider == mailbox_icloud_url.PROVIDER:
            messages = mailbox_icloud_url.snapshot_icloud_url_messages(
                mailbox,
                limit=25,
                proxy=resolve_mailbox_proxy(proxy),
            )
        else:
            messages = fetch_mailbox_messages(mailbox, limit=1, proxy=proxy)
        message_id = _message_id(messages[0]) if messages else ""
        mailbox.seen_message_id = message_id
        mailbox.seen_message_ids = tuple(
            message_id for message_id in (_message_id(message) for message in messages) if message_id
        )
        mailbox.seen_message_received_ts = _message_received_ts(messages[0]) if messages else 0
        # A real log record, not a print.  ``print`` never reaches
        # sms_tool.log (the file handlers only receive logging records), so an
        # invisible baseline makes a later ``email_otp_poll_timeout``
        # impossible to attribute -- you cannot tell "the mail never arrived"
        # from "the baseline swallowed it".  2026-09-11 cost a whole batch to
        # exactly that ambiguity.
        _LOGGER.info(
            "Mailbox baseline snapshot provider=%s result=ok seen_ids=%d newest_ts=%s",
            provider,
            len(mailbox.seen_message_ids),
            mailbox.seen_message_received_ts,
            extra={
                "event": "mailbox_baseline_snapshot",
                "provider": provider,
                "result": "ok",
                "seen_id_count": len(mailbox.seen_message_ids),
                "seen_newest_ts": mailbox.seen_message_received_ts,
            },
        )
        return message_id
    except Exception as e:
        # Also a log record: a silently swallowed snapshot failure leaves the
        # baseline empty, which is *not* harmless -- without it the poll can
        # pick up a stale code from an earlier attempt.
        _LOGGER.warning(
            "Mailbox baseline snapshot provider=%s result=error error=%s",
            provider,
            e,
            extra={
                "event": "mailbox_baseline_snapshot",
                "provider": provider,
                "result": "error",
                "seen_id_count": 0,
            },
        )
        if isinstance(e, (MailboxEndpointUnavailableError, MailboxAuthInvalidError)):
            raise
        return ""


def _create_cfworker_mailboxes(args=None):
    return mailbox_cfworker._create_cfworker_mailboxes(
        args=args,
        email_cfg=mailbox_email_config(),
        client_func=_cfworker_client,
    )


def _create_smailr_mailboxes(args=None):
    args = args or argparse.Namespace()
    count = max(1, _coerce_int(getattr(args, "count", 1)))
    domain = str(getattr(args, "smailr_domain", None) or "")
    return mailbox_smailr.create_smailr_mailboxes(count, domain=domain)


def _default_nb_register_token_file():
    return str(resolve_config_file(None))


def _configured_token_file(value):
    """Resolve ``email_registration.token_file`` (relative means: config directory)."""
    text = str(value or "").strip()
    return str(resolve_config_file(text)) if text else ""


def _gmail_mailbox_from_token_files(email):
    target_email = str(email or "").strip().lower()
    if not target_email or "@" not in target_email:
        return None
    paths = []
    configured = _configured_token_file(mailbox_email_config().get("token_file"))
    if configured:
        paths.append(configured)
    paths.append(_default_nb_register_token_file())
    seen = set()
    for path in paths:
        path_key = str(path or "")
        if not path_key or path_key in seen:
            continue
        seen.add(path_key)
        for record in _parse_mailbox_token_file(path):
            if mailbox_gmail.is_gmail_mailbox(record) and str(record.email or "").strip().lower() == target_email:
                return record
    return None


def _gmail_mailbox_from_config(args=None):
    args = args or argparse.Namespace()
    cfg = _gmail_cfg()
    email_cfg = mailbox_email_config()
    requested_email = (getattr(args, "email", None) or cfg.get("email") or email_cfg.get("email") or "").strip().lower()
    if not requested_email:
        return None
    if not mailbox_gmail.is_gmail_mailbox(MailboxAccount(email=requested_email, provider="gmail")):
        return None
    email = requested_email
    cfg_email = str(cfg.get("email") or "").strip().lower()
    cfg_matches = bool(cfg_email and cfg_email == email)
    if cfg_matches:
        email = cfg_email
    explicit_password = str(getattr(args, "email_password", None) or "").strip()
    explicit_refresh_token = str(getattr(args, "email_refresh_token", None) or "").strip()
    explicit_access_token = str(getattr(args, "email_access_token", None) or "").strip()
    if not cfg_matches and not any([explicit_password, explicit_refresh_token, explicit_access_token]):
        token_mailbox = _gmail_mailbox_from_token_files(email)
        if token_mailbox is not None:
            return token_mailbox
        return None
    password = (
        explicit_password
        or (cfg.get("app_password") if cfg_matches else "")
        or (cfg.get("password") if cfg_matches else "")
        or (email_cfg.get("password") if cfg_matches else "")
        or ""
    ).strip()
    refresh_token = (
        explicit_refresh_token
        or (cfg.get("refresh_token") if cfg_matches else "")
        or (email_cfg.get("refresh_token") if cfg_matches else "")
        or ""
    ).strip()
    access_token = (
        explicit_access_token
        or (cfg.get("access_token") if cfg_matches else "")
        or (email_cfg.get("access_token") if cfg_matches else "")
        or ""
    ).strip()
    client_id = str(cfg.get("client_id") or "").strip() if cfg_matches else ""
    client_secret = str(cfg.get("client_secret") or "").strip() if cfg_matches else ""
    sender_name = str(cfg.get("sender_name") or "").strip() if cfg_matches else ""
    login_password = str(cfg.get("login_password") or "").strip() if cfg_matches else ""
    auth_mode = str(cfg.get("auth_mode") or "").strip().lower() if cfg_matches else ""
    if not _gmail_enabled() and not any([password, refresh_token, access_token, client_id, client_secret]):
        return None
    if not auth_mode:
        if refresh_token and client_id and client_secret:
            auth_mode = "oauth_refresh"
        elif password:
            auth_mode = "app_password"
    return MailboxAccount(
        email=email,
        password=password,
        login_password=login_password,
        refresh_token=refresh_token,
        access_token=access_token,
        source="config",
        provider="gmail",
        token=client_id,
        client_secret=client_secret,
        auth_mode=auth_mode,
        sender_name=sender_name,
    )


def mailbox_from_config(args=None):
    args = args or argparse.Namespace()
    remail_cfg = mailbox_remail._remail_cfg()
    remail_token = str(
        getattr(args, "remail_token", None)
        or os.environ.get("REMAIL_SERVICE_TOKEN")
        or remail_cfg.get("service_token")
        or ""
    ).strip()
    gmail_mailbox = _gmail_mailbox_from_config(args)
    if gmail_mailbox is not None and not remail_token:
        return gmail_mailbox
    email = (getattr(args, "email", None) or mailbox_email_config().get("email") or "").strip().lower()
    if not email and remail_token:
        email = str(remail_cfg.get("delivery_email") or "").strip().lower()
    if not email:
        return None
    if remail_token:
        return MailboxAccount(
            email=email,
            source="remail_config",
            provider="remail",
            token=remail_token,
            order_no=str(remail_cfg.get("order_no") or "").strip(),
        )
    return MailboxAccount(
        email=email,
        password=(getattr(args, "email_password", None) or mailbox_email_config().get("password") or "").strip(),
        refresh_token=(
            getattr(args, "email_refresh_token", None) or mailbox_email_config().get("refresh_token") or ""
        ).strip(),
        access_token=(
            getattr(args, "email_access_token", None) or mailbox_email_config().get("access_token") or ""
        ).strip(),
        source="config",
        provider="graph",
    )


# moved _parse_mailbox_token_file to dedicated mailbox module.

# moved _parse_mailbox_password_file to dedicated mailbox module.

# moved _parse_chatai_mailbox_file to dedicated mailbox module.


def load_mailbox_pool(args=None):
    args = args or argparse.Namespace()
    if getattr(args, "buy_remail_mailbox", False):
        mode = getattr(args, "remail_service_mode", None) or "purchase"
        pool = mailbox_remail._create_remail_mailboxes(args, service_mode=mode)
    elif getattr(args, "remail_service_mode", None):
        pool = mailbox_remail._create_remail_mailboxes(args, service_mode=args.remail_service_mode)
    elif getattr(args, "buy_cfworker_mailbox", False):
        pool = _create_cfworker_mailboxes(args)
    elif getattr(args, "buy_smailr_mailbox", False):
        pool = _create_smailr_mailboxes(args)
    elif getattr(args, "chatai_mailbox_file", None):
        pool = _parse_chatai_mailbox_file(args.chatai_mailbox_file)
    elif getattr(args, "mailbox_file", None):
        pool = _parse_mailbox_token_file(args.mailbox_file)
    else:
        direct = mailbox_from_config(args)
        if direct:
            pool = [direct]
        else:
            configured = _configured_token_file(mailbox_email_config().get("token_file"))
            pool = _parse_mailbox_token_file(configured or _default_nb_register_token_file())
    pool = mailbox_remail.filter_dead_remail_mailboxes(pool)
    prune_quarantine_against_pool(pool)
    return filter_quarantined_mailboxes(pool)


def ensure_mailbox_account(mailbox=None):
    if mailbox:
        filtered = mailbox_remail.filter_dead_remail_mailboxes([mailbox])
        return filtered[0] if filtered else None
    if remail_enabled():
        return mailbox_remail._create_remail_order(service_mode="code")
    return None


def _ms_oauth_refresh(mailbox, proxy=None, scope_override=None):
    mailbox_graph.curl_requests = curl_requests
    return mailbox_graph.ms_oauth_refresh(mailbox, mailbox_email_config(), proxy=proxy, scope_override=scope_override)


def _gmail_oauth_refresh(mailbox, proxy=None, scope_override=None):
    return mailbox_gmail.refresh_gmail_access_token(mailbox, _gmail_cfg(), proxy=proxy, scope_override=scope_override)


def email_otp_settle_seconds():
    try:
        cfg = mailbox_email_config()
        if "otp_settle_seconds" in cfg:
            return max(0.0, float(cfg.get("otp_settle_seconds", 0)))
        return max(0.0, float(cfg.get("cfworker_otp_settle_seconds", 3)))
    except Exception:
        return 3.0


# OTP candidate ordering moved to sms_tool.mailbox.mail_otp.


def _outlook_imap_enabled():
    cfg = mailbox_email_config()
    value = cfg.get("outlook_imap_enabled", True)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _outlook_imap_folders():
    cfg = mailbox_email_config()
    configured = cfg.get("outlook_imap_folders")
    if isinstance(configured, str) and configured.strip():
        return [part.strip() for part in configured.split(",") if part.strip()]
    if isinstance(configured, list):
        return [str(part).strip() for part in configured if str(part).strip()]
    return list(outlook_imap_client.DEFAULT_FOLDERS)


def _gmail_imap_enabled():
    cfg = _gmail_cfg()
    if "imap_enabled" in cfg:
        return _bool_like(cfg.get("imap_enabled"), True)
    return True


def _gmail_imap_folders():
    cfg = _gmail_cfg()
    configured = cfg.get("imap_folders")
    if isinstance(configured, str) and configured.strip():
        return [part.strip() for part in configured.split(",") if part.strip()]
    if isinstance(configured, list):
        return [str(part).strip() for part in configured if str(part).strip()]
    return list(mailbox_gmail.DEFAULT_IMAP_FOLDERS)


def _gmail_imap_host():
    return (
        str(_gmail_cfg().get("imap_host") or mailbox_gmail.DEFAULT_IMAP_HOST).strip() or mailbox_gmail.DEFAULT_IMAP_HOST
    )


def _gmail_imap_port():
    try:
        return int(_gmail_cfg().get("imap_port") or mailbox_gmail.DEFAULT_IMAP_PORT)
    except Exception:
        return mailbox_gmail.DEFAULT_IMAP_PORT


def mailbox_has_inbox_credentials(mailbox):
    return mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.has_credentials(
        mailbox,
        mailbox_email_config(),
    )


def latest_email_otp_candidate(mailbox, keyword="", issued_after_unix=0, proxy=None, override_messages=None):
    latest = None
    seen_message_id = str(getattr(mailbox, "seen_message_id", "") or "").strip()
    seen_message_ids = {
        str(message_id or "").strip()
        for message_id in (getattr(mailbox, "seen_message_ids", ()) or ())
        if str(message_id or "").strip()
    }
    if seen_message_id:
        seen_message_ids.add(seen_message_id)
    seen_message_received_ts = _coerce_int(getattr(mailbox, "seen_message_received_ts", 0))
    messages = override_messages if override_messages is not None else fetch_mailbox_messages(mailbox, proxy=proxy)
    if _email_otp_candidate is _ORIG_EMAIL_OTP_CANDIDATE and _message_id is _ORIG_MESSAGE_ID:
        return pick_latest_otp_candidate(
            messages,
            mailbox_email=str(getattr(mailbox, "email", "") or ""),
            requires_sender_filter=_requires_openai_sender_filter(mailbox),
            keyword=keyword,
            issued_after_unix=_coerce_int(issued_after_unix),
            seen_message_ids=seen_message_ids,
            seen_message_received_ts=seen_message_received_ts,
        )
    for msg in messages:
        if _message_id(msg) in seen_message_ids:
            continue
        candidate = _email_otp_candidate(mailbox, msg, keyword=keyword, issued_after_unix=issued_after_unix)
        if not candidate:
            continue
        candidate_ts = _coerce_int(candidate.get("received_ts"))
        if seen_message_received_ts and candidate_ts and candidate_ts < seen_message_received_ts:
            continue
        if latest is None:
            latest = candidate
            continue
        latest_ts = _coerce_int(latest.get("received_ts"))
        if candidate_ts and latest_ts:
            if candidate_ts > latest_ts:
                latest = candidate
        elif not latest_ts:
            latest = candidate
    return latest


def fetch_mailbox_messages(
    mailbox,
    limit=25,
    proxy=None,
    include_body=False,
    *,
    runtime_config: ConfigInput = None,
    registry=None,
):
    proxy_candidates = mailbox_proxy_candidates(proxy, runtime_config)
    proxy = proxy_candidates[0] if proxy_candidates else resolve_mailbox_proxy(proxy, runtime_config)
    cfg = mailbox_email_config(runtime_config)

    # Try registered provider strategies in order (cfworker → remail → icloud → gmail → Graph API fallback)
    fetcher = mailbox_strategies.resolve_message_fetcher(mailbox, cfg, registry=registry)
    if fetcher is not None:
        try:
            return fetcher(
                mailbox,
                limit=limit,
                proxy=proxy,
                include_body=include_body,
                email_cfg=cfg,
                runtime_config=runtime_config,
                registry=registry,
            )
        except Exception as exc:
            # Graph fallback error will be raised below; for provider-specific
            # errors we let it propagate so the caller can see the real cause.
            print(f"[mailbox fetch error via strategy: {exc}]")
            raise

    # Should never reach here (Graph API is catch-all), but guard anyway
    raise RuntimeError("no mailbox message fetcher resolved")


# Message recipient extraction moved to sms_tool.mailbox.mail_otp.


DEFAULT_OTP_TIMEOUT_SECONDS = 300
# Measured across 711 live ReMail OTP deliveries (2026-12-06): 705/708 no-resend
# codes arrived <= 20s (p50=6.6s, p95=12.6s) and all 3 post-resend hits arrived
# within 3s. Cap default ReMail wait at 38s (20s + resend + 18s).
DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS = 38


def default_otp_timeout_for_provider(provider: object) -> int:
    """Single owner for provider-aware default OTP poll timeout."""
    if str(provider or "").strip().lower() == "remail":
        return DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS
    return DEFAULT_OTP_TIMEOUT_SECONDS


def poll_email_otp(
    mailbox,
    subject_keyword="",
    timeout=None,
    issued_after_unix=0,
    proxy=None,
    excluded_otps=None,
    *,
    runtime_config: ConfigInput = None,
    registry=None,
):
    cfg = mailbox_email_config(runtime_config)
    provider = str(getattr(mailbox, "provider", "") or "")
    if timeout is None:
        timeout = default_otp_timeout_for_provider(provider)

    issued_after_unix = provider_otp_issued_after(mailbox, issued_after_unix, runtime_config)
    proxy_candidates = mailbox_proxy_candidates(proxy, runtime_config)
    proxy = proxy_candidates[0] if proxy_candidates else resolve_mailbox_proxy(proxy, runtime_config)

    # Try registered OTP pollers in order (cfworker -> remail -> Graph API fallback graph_otp_poll)
    poller = mailbox_strategies.resolve_otp_poller(mailbox, cfg, registry=registry)
    if poller is not None:
        try:
            poll_kwargs = {
                "subject_keyword": subject_keyword,
                "timeout": timeout,
                "issued_after_unix": issued_after_unix,
                "proxy": proxy,
                "excluded_otps": excluded_otps,
                "runtime_config": runtime_config,
                "registry": registry,
            }
            if provider.strip().lower() == "remail":
                poll_kwargs["proxy_candidates"] = proxy_candidates
            # Which backend actually serves the wait was invisible before: the
            # facade dispatches by provider, so a run stuck at the OTP timeout
            # gave no hint whether it went through cfworker/remail/graph or
            # which proxy route it took.  Proxy values are credentials and are
            # deliberately NOT logged -- only the candidate count.
            #
            # NOTE: registration does NOT come through here.  The handler calls
            # `MailboxService.poll_otp` (passed as poll_otp_fn), which resolves its
            # own adapter.  This hook covers auth_flow / codex_oauth / email-change;
            # the registration lane is covered in mailbox/service.py.
            _LOGGER.info(
                "Mailbox OTP poll dispatch provider=%s poller=%s timeout=%ss proxy_candidates=%d",
                provider or "unknown",
                getattr(poller, "__name__", type(poller).__name__),
                timeout,
                len(proxy_candidates or []),
                extra={
                    "event": "mailbox_otp_poll_dispatch",
                    "provider": provider,
                    "poller": getattr(poller, "__name__", type(poller).__name__),
                    "otp_timeout_s": timeout,
                    "proxy_candidate_count": len(proxy_candidates or []),
                },
            )
            return poller(
                mailbox,
                **poll_kwargs,
            )
        except Exception as exc:
            print(f"[poll_otp error via strategy: {exc}]")
            raise

    # Should never reach here (Graph API is catch-all poller)
    raise RuntimeError("no OTP poller resolved")


def _cfworker_otp_settle_seconds():
    return mailbox_cfworker._cfworker_otp_settle_seconds(mailbox_email_config())


def _cfworker_poll_proxy_enabled():
    return mailbox_cfworker._cfworker_poll_proxy_enabled(mailbox_email_config())


def _cfworker_direct_fallback_enabled():
    return mailbox_cfworker._cfworker_direct_fallback_enabled(mailbox_email_config())


def _poll_cfworker_otp(
    mailbox,
    subject_keyword="",
    timeout=300,
    issued_after_unix=0,
    proxy=None,
    excluded_otps=None,
    runtime_config: ConfigInput = None,
    registry=None,
):
    return mailbox_cfworker._poll_cfworker_otp(
        mailbox,
        subject_keyword=subject_keyword,
        timeout=timeout,
        issued_after_unix=issued_after_unix,
        proxy=proxy,
        email_cfg=mailbox_email_config(runtime_config),
        otp_poll_interval_func=otp_poll_interval,
        fetch_messages_func=lambda account, **kwargs: fetch_mailbox_messages(
            account,
            runtime_config=runtime_config,
            registry=registry,
            **kwargs,
        ),
        excluded_otps=excluded_otps,
    )


def _latest_cfworker_otp_candidate(mailbox, keyword="", issued_after_unix=0, seen_message_id="", proxy=None):
    return mailbox_cfworker._latest_cfworker_otp_candidate(
        mailbox,
        keyword=keyword,
        issued_after_unix=issued_after_unix,
        seen_message_id=seen_message_id,
        proxy=proxy,
        fetch_messages_func=fetch_mailbox_messages,
    )


def fetch_mailbox_messages_local(mailbox, limit=25, proxy=None):
    """Fetch messages using local Graph API / IMAP only."""
    proxy = resolve_mailbox_proxy(proxy)
    if getattr(mailbox, "provider", "") == "cfworker":
        return mailbox_cfworker._fetch_cfworker_messages(
            mailbox,
            limit=limit,
            proxy=proxy,
            email_cfg=mailbox_email_config(),
            client_func=_cfworker_client,
        )
    if mailbox_gmail.is_gmail_mailbox(mailbox):
        if not _gmail_imap_enabled():
            raise RuntimeError("gmail imap is disabled in config")
        return mailbox_gmail.fetch_gmail_imap_messages(
            mailbox,
            token_fetcher=lambda scope: _gmail_oauth_refresh(mailbox, proxy=proxy, scope_override=scope),
            folders=_gmail_imap_folders(),
            limit=limit,
            host=_gmail_imap_host(),
            port=_gmail_imap_port(),
            proxy=proxy,
        )
    graph_error = None
    graph_messages = []
    try:
        cfg = mailbox_email_config()
        token = mailbox.access_token or _ms_oauth_refresh(mailbox, proxy=proxy)
        graph_url = cfg.get("graph_messages_url", "https://graph.microsoft.com/v1.0/me/messages")
        params = {
            "$top": str(max(1, min(int(limit or 25), 100))),
            "$orderby": "receivedDateTime desc",
            "$select": "id,subject,from,bodyPreview,body,toRecipients,ccRecipients,bccRecipients,internetMessageHeaders,receivedDateTime",
        }
        headers = {
            "Authorization": "Bearer " + token,
            "Accept": "application/json",
            "Prefer": 'outlook.body-content-type="text"',
        }
        # curl_cffi's ``ProxySpec`` is a ``TypedDict``; a plain ``{"http": ..,
        # "https": ..}`` mapping is accepted at runtime and is what every other
        # call site in this repo passes (see payment/wire.py). Annotating as
        # ``Any`` states that instead of pretending the shapes differ.
        proxies: Any = {"http": proxy, "https": proxy} if proxy else None
        r = curl_requests.get(
            graph_url, params=params, headers=headers, proxies=proxies, impersonate="chrome124", timeout=30
        )
        if r.status_code in (401, 403):
            token = _ms_oauth_refresh(mailbox, proxy=proxy)
            headers["Authorization"] = "Bearer " + token
            r = curl_requests.get(
                graph_url, params=params, headers=headers, proxies=proxies, impersonate="chrome124", timeout=30
            )
        try:
            body = r.json()
        except Exception:
            body = {"raw": r.text[:500]}
        if r.status_code < 200 or r.status_code >= 300:
            raise RuntimeError(f"Graph messages failed: {body}")
        graph_messages = body.get("value", [])
    except Exception as exc:
        graph_error = exc

    imap_messages = []
    if _outlook_imap_enabled() and outlook_imap_client.is_outlook_mailbox(mailbox):
        try:
            imap_messages = outlook_imap_client.fetch_outlook_imap_messages(
                mailbox,
                token_fetcher=lambda scope: _ms_oauth_refresh(mailbox, proxy=proxy, scope_override=scope),
                folders=_outlook_imap_folders(),
                limit=limit,
            )
        except MailboxTokenExpiredError:
            if graph_error:
                raise
        except Exception as exc:
            print(f"[outlook imap error: {exc}]")

    merged = []
    seen = set()
    for msg in list(graph_messages or []) + list(imap_messages or []):
        key = _message_id(msg) or (str(msg.get("internetMessageId") or "") if isinstance(msg, dict) else "")
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        merged.append(msg)
    if merged:
        return merged
    if graph_error:
        raise graph_error
    return []
