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
from curl_cffi import requests as curl_requests  # noqa: F401  (tests patch mailbox_module.curl_requests)
from ..providers.mailbox_graph import MailboxTokenExpiredError  # noqa: F401  (strategies import it from here)
from .mail_otp import message_received_ts as _message_received_ts  # noqa: F401  (tests patch it here)


from ..providers import mailbox_gmail
from .mail_otp import (
    candidate_is_newer as candidate_is_newer,
    email_otp_candidate as _email_otp_candidate,
    extract_otp_from_text,
    message_id as _message_id,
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
from .quarantine import filter_quarantined_mailboxes, prune_quarantine_against_pool
from ..providers import mailbox_icloud_url
from ..providers import mailbox_smailr
from . import strategies as mailbox_strategies

_LOGGER = logging.getLogger(__name__)
# Re-exports from the split modules (2026-12-20 deep scan D7).
from . import config as _mb_config
from .config import (  # noqa: F401
    CFG,
    _bool_like,
    _cfworker_cfg,
    _cfworker_client,
    _cfworker_direct_fallback_enabled,
    _cfworker_otp_settle_seconds,
    _cfworker_poll_proxy_enabled,
    _coerce_int,
    _config_data,
    _configured_mailbox_proxy,
    _configured_token_file,
    _default_nb_register_token_file,
    _gmail_cfg,
    _gmail_enabled,
    _gmail_imap_enabled,
    _gmail_imap_folders,
    _gmail_imap_host,
    _gmail_imap_port,
    _gmail_oauth_refresh,
    _ms_oauth_refresh,
    _normalize_mailbox_proxy,
    _outlook_imap_enabled,
    _outlook_imap_folders,
    email_otp_settle_seconds,
    mailbox_email_config,
    mailbox_proxy_candidates,
    otp_poll_interval,
    remail_enabled,
    resolve_mailbox_proxy,
)
from .polling import (  # noqa: F401
    DEFAULT_ICLOUD_OTP_TIMEOUT_SECONDS,
    DEFAULT_OTP_TIMEOUT_SECONDS,
    DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS,
    _latest_cfworker_otp_candidate,
    _poll_cfworker_otp,
    default_otp_timeout_for_provider,
    fetch_mailbox_messages,
    fetch_mailbox_messages_local,
    latest_email_otp_candidate,
    poll_email_otp,
    provider_otp_issued_after,
    snapshot_mailbox_message,
)

# MailboxAccount and parsers moved to mailbox_types/mailbox_parsers.
# Deprecated monkeypatch hook for older integrations. Production composition
# injects RuntimeConfig through MailboxService and leaves this as None.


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
            client_func=_mb_config._cfworker_client,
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


# moved _normalize_mailbox_email to dedicated mailbox module.


def _create_cfworker_mailboxes(args=None):
    return mailbox_cfworker._create_cfworker_mailboxes(
        args=args,
        email_cfg=mailbox_email_config(),
        client_func=_mb_config._cfworker_client,
    )


def _create_smailr_mailboxes(args=None):
    args = args or argparse.Namespace()
    count = max(1, _coerce_int(getattr(args, "count", 1)))
    domain = str(getattr(args, "smailr_domain", None) or "")
    return mailbox_smailr.create_smailr_mailboxes(count, domain=domain)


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


# OTP candidate ordering moved to sms_tool.mailbox.mail_otp.


def mailbox_has_inbox_credentials(mailbox):
    return mailbox_strategies.DEFAULT_MAILBOX_PROVIDERS.has_credentials(
        mailbox,
        mailbox_email_config(),
    )


# Message recipient extraction moved to sms_tool.mailbox.mail_otp.


# Measured across 711 live ReMail OTP deliveries (2026-12-06): 705/708 no-resend
# codes arrived <= 20s (p50=6.6s, p95=12.6s) and all 3 post-resend hits arrived
# within 3s. Cap default ReMail wait at 38s (20s + resend + 18s).
