"""Mailbox message fetching and OTP polling (split from ``mailbox/router.py``).

Split out of ``mailbox/router.py`` (2026-12-20 deep scan D7); the parent
module re-exports every name so the facade surface is unchanged.
"""

from __future__ import annotations

import logging

_LOGGER = logging.getLogger(__name__)

from . import config as _mb_config
from . import strategies as mailbox_strategies
from ..config import ConfigInput
from ..providers import mailbox_cfworker
from ..providers import mailbox_gmail
from ..providers import mailbox_icloud_url
from ..providers import outlook_imap_client
from ..providers.mailbox_graph import MailboxAuthInvalidError
from ..providers.mailbox_graph import MailboxTokenExpiredError
from .errors import MailboxEndpointUnavailableError
from .mail_otp import requires_openai_sender_filter as _requires_openai_sender_filter
from .mail_otp import email_otp_candidate as _email_otp_candidate
from .mail_otp import message_id as _message_id
from .mail_otp import message_received_ts as _message_received_ts
from .mail_otp import pick_latest_otp_candidate
from curl_cffi import requests as curl_requests
from typing import Any

_ORIG_EMAIL_OTP_CANDIDATE = _email_otp_candidate
_ORIG_MESSAGE_ID = _message_id


def provider_otp_issued_after(mailbox, issued_after_unix, runtime_config: ConfigInput = None):
    issued_after_unix = _mb_config._coerce_int(issued_after_unix)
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
            _mb_config.mailbox_email_config(runtime_config).get(
                f"{provider}_otp_issued_after_grace_seconds", defaults[provider]
            )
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
                proxy=_mb_config.resolve_mailbox_proxy(proxy),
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
    seen_message_received_ts = _mb_config._coerce_int(getattr(mailbox, "seen_message_received_ts", 0))
    messages = override_messages if override_messages is not None else fetch_mailbox_messages(mailbox, proxy=proxy)
    if _email_otp_candidate is _ORIG_EMAIL_OTP_CANDIDATE and _message_id is _ORIG_MESSAGE_ID:
        return pick_latest_otp_candidate(
            messages,
            mailbox_email=str(getattr(mailbox, "email", "") or ""),
            requires_sender_filter=_requires_openai_sender_filter(mailbox),
            keyword=keyword,
            issued_after_unix=_mb_config._coerce_int(issued_after_unix),
            seen_message_ids=seen_message_ids,
            seen_message_received_ts=seen_message_received_ts,
        )
    for msg in messages:
        if _message_id(msg) in seen_message_ids:
            continue
        candidate = _email_otp_candidate(mailbox, msg, keyword=keyword, issued_after_unix=issued_after_unix)
        if not candidate:
            continue
        candidate_ts = _mb_config._coerce_int(candidate.get("received_ts"))
        if seen_message_received_ts and candidate_ts and candidate_ts < seen_message_received_ts:
            continue
        if latest is None:
            latest = candidate
            continue
        latest_ts = _mb_config._coerce_int(latest.get("received_ts"))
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
    proxy_candidates = _mb_config.mailbox_proxy_candidates(proxy, runtime_config)
    proxy = proxy_candidates[0] if proxy_candidates else _mb_config.resolve_mailbox_proxy(proxy, runtime_config)
    cfg = _mb_config.mailbox_email_config(runtime_config)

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


DEFAULT_OTP_TIMEOUT_SECONDS = 300

DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS = 38

#: icloud_url poll budget. 7 recorded polls across 5 processes (2026-12-26 ..
#: 12-30) all burned their full 253-295 s and never delivered a code, and the
#: 16:20 batch spent 253 s of a 323 s run on one poll. 90 s matches the
#: provider's own ``_otp_issued_after_grace_seconds`` default.
DEFAULT_ICLOUD_OTP_TIMEOUT_SECONDS = 90


def default_otp_timeout_for_provider(provider: object) -> int:
    """Single owner for provider-aware default OTP poll timeout."""
    name = str(provider or "").strip().lower()
    if name == "remail":
        return DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS
    if name == mailbox_icloud_url.PROVIDER:
        return DEFAULT_ICLOUD_OTP_TIMEOUT_SECONDS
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
    cfg = _mb_config.mailbox_email_config(runtime_config)
    provider = str(getattr(mailbox, "provider", "") or "")
    if timeout is None:
        timeout = default_otp_timeout_for_provider(provider)

    issued_after_unix = provider_otp_issued_after(mailbox, issued_after_unix, runtime_config)
    proxy_candidates = _mb_config.mailbox_proxy_candidates(proxy, runtime_config)
    proxy = proxy_candidates[0] if proxy_candidates else _mb_config.resolve_mailbox_proxy(proxy, runtime_config)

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
        email_cfg=_mb_config.mailbox_email_config(runtime_config),
        otp_poll_interval_func=_mb_config.otp_poll_interval,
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
    proxy = _mb_config.resolve_mailbox_proxy(proxy)
    if getattr(mailbox, "provider", "") == "cfworker":
        return mailbox_cfworker._fetch_cfworker_messages(
            mailbox,
            limit=limit,
            proxy=proxy,
            email_cfg=_mb_config.mailbox_email_config(),
            client_func=_mb_config._cfworker_client,
        )
    if mailbox_gmail.is_gmail_mailbox(mailbox):
        if not _mb_config._gmail_imap_enabled():
            raise RuntimeError("gmail imap is disabled in config")
        return mailbox_gmail.fetch_gmail_imap_messages(
            mailbox,
            token_fetcher=lambda scope: _mb_config._gmail_oauth_refresh(mailbox, proxy=proxy, scope_override=scope),
            folders=_mb_config._gmail_imap_folders(),
            limit=limit,
            host=_mb_config._gmail_imap_host(),
            port=_mb_config._gmail_imap_port(),
            proxy=proxy,
        )
    graph_error = None
    graph_messages = []
    try:
        cfg = _mb_config.mailbox_email_config()
        token = mailbox.access_token or _mb_config._ms_oauth_refresh(mailbox, proxy=proxy)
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
            token = _mb_config._ms_oauth_refresh(mailbox, proxy=proxy)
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
    if _mb_config._outlook_imap_enabled() and outlook_imap_client.is_outlook_mailbox(mailbox):
        try:
            imap_messages = outlook_imap_client.fetch_outlook_imap_messages(
                mailbox,
                token_fetcher=lambda scope: _mb_config._ms_oauth_refresh(mailbox, proxy=proxy, scope_override=scope),
                folders=_mb_config._outlook_imap_folders(),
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
