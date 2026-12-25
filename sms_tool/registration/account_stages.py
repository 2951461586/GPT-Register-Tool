"""Account creation, session readiness, and access-token probe stages.

Split out of ``registration_handlers`` so the orchestrator module owns stage
ordering and workflow lifecycle, while this module owns the post-OTP account
creation and session/AT verification stages:

* ``prime_about_you_page_enabled`` / ``prime_about_you_page`` -- optional
  ``/about-you`` navigation prime before ``create_account``
* ``create_account_disallowed_backoff_delays`` / ``post_create_account_with_backoff``
  -- bounded retry ladder for ``registration_disallowed`` with fresh Sentinel proofs
* ``create_account`` / ``record_create_account_response`` / ``mark_partial_registration``
  -- ``create_account`` wire execution, response folding, and dead-end ledger marking
* ``fetch_auth_session`` -- NextAuth session fetch and existing-account login fallback
* ``probe_access_token`` -- post-session access token validation probe

Collaborators are reached via the workflow instance passed as ``workflow`` (its
``runtime``, ``r`` operations interface, and delegating methods), never by
importing ``registration_handlers`` at runtime, avoiding any import cycle. The
parameter is annotated with ``RegistrationWorkflow`` under ``TYPE_CHECKING``
so the type checker validates every attribute and delegate the stages touch.
"""

from __future__ import annotations

import contextlib
import json
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse
from ..kernel.native_loader import load_native_module

_NATIVE_ACCOUNT_STAGES_URL = load_native_module(
    "sms-registration-rs", "sms_registration_rs.account_stages_url", "RUST_ANYTHING_UNIT_ACCOUNT_STAGES_URL"
)
_NATIVE_STRIP_PROMPT_QUERY = getattr(_NATIVE_ACCOUNT_STAGES_URL, "_strip_prompt_query", None)

from curl_cffi import requests as curl_requests

from . import checkpoint as registration_checkpoint
from . import warmup as _warmup
from ..desktop.ipc import emit_event
from ..kernel.failure_registry import PASSWORDLESS_SIGNUP_CODE, is_passwordless_signup_mismatch
from ..observability.operator_output import emit as _emit
from .cancel import RegistrationCancelled, cancellable_sleep
from .flags import registration_flag
from .protocol_helpers import (
    _create_account_response_line,
    _is_existing_login_dead_end_error,
    _login_probe_password,
    _new_registration_session,
    _safe_int,
)
from .retry_guard import RegistrationRetryGuard
from ..kernel.sanitizer import account_reference, describe_exception
from ..observability.telemetry import current_run_id

if TYPE_CHECKING:  # pragma: no cover - import cycle guard for type checkers only
    from .state import RegistrationWorkflow

#: Keep the ``sms_tool.registration.handlers`` logger channel so ``sms_tool.log``
#: category tagging (``注册``) and ``assertLogs("sms_tool.registration.handlers")``
#: contract tests observe the same stream after the module split.
_LOGGER = logging.getLogger("sms_tool.registration.handlers")


def prime_about_you_page_enabled(workflow: RegistrationWorkflow) -> bool:
    """``registration.prime_about_you_page`` (default **False**).

    **Why this exists.**  ``create_account`` POSTs with
    ``Referer: {auth_base}/about-you`` -- the request *claims* the profile
    page state, but nothing ever navigates there.  This is the same shape
    of gap the password page had (``_prime_create_account_password_page``):
    a Referer asserting a page state that no GET established.  turb's
    protocol client navigates to about-you first and says why
    (``navigate_about_you``: "先真实导航到 about-you，让 auth session/page
    state 与 create_account 一致"), and SunnyRegister issues a
    ``client_auth_session_dump`` GET for the same purpose.

    Off by default: create_account currently answers 200 on healthy runs;
    adding a request to a working stage needs its own A/B
    (``p1-6-prime-about-you-page``) first.  Non-fatal by contract: an
    unexpected landing is reported, never raised, so this cannot turn a
    healthy stage into a new failure mode.
    """
    return registration_flag(workflow.config, "prime_about_you_page", False)


def prime_about_you_page(workflow: RegistrationWorkflow) -> None:
    """GET ``/about-you`` so the profile-page state exists before the POST.

    Only the navigation gap turb closes with ``navigate_about_you``; the
    OTP continue step may already have landed here, in which case the GET
    is idempotent navigation, not a new state.  Deliberately **non-fatal**:
    the POST's own verdict is the contract, and a failed prime must not
    abort a stage that works without it.
    """
    s = workflow.runtime
    try:
        response = workflow.r._follow_continue_url(
            s.session,
            f"{s.auth_base}/about-you",
            s.base_headers,
            referer=f"{s.auth_base}/email-verification",
            label="About you page prime",
        )
        final_url = str(getattr(response, "url", "") or "")
        if "/about-you" not in final_url:
            _emit(_LOGGER, "  About you page prime landed off the profile step: %s", final_url[:120])
    except Exception as exc:  # broad-except: compat
        _emit(_LOGGER, "  About you page prime warning: %s", describe_exception(exc))


def create_account_disallowed_backoff_delays(workflow: RegistrationWorkflow) -> tuple[int, ...]:
    """Bounded retry delays for ``registration_disallowed`` on create_account.

    ``registration.create_account_disallowed_backoff`` (default **False**).

    **Why this exists.**  SunnyRegister ``_create_account`` measures that
    OpenAI can temporarily reject a fresh registration right after the OTP
    is accepted while its IP/Sentinel risk window settles, and Remail
    addresses are especially sensitive to that window; its protocol client
    retries with a bounded long backoff (``[8, 20, 45]`` seconds, refreshing
    the Sentinel proof each round) and only for that mailbox family.
    This repo classifies ``registration_disallowed`` as the terminal
    ``account`` class (``failure_registry``), so one transient rejection
    permanently dead-ends the address.

    Off by default: the classification as ``account`` is the current
    contract and every retry spends a Sentinel proof; whether the risk
    window is real on this repo's exits needs its own A/B
    (``p1-7-create-disallowed-backoff``).  When enabled, the retry keeps
    the same ``account``-class terminal verdict if the final attempt also
    fails -- the toggle changes *when* the verdict is reached, never *what*
    it eventually says.
    """
    if not registration_flag(workflow.config, "create_account_disallowed_backoff", False):
        return ()
    return (8, 20, 45)


def create_account(workflow: RegistrationWorkflow) -> None:
    r = workflow.r
    s = workflow.runtime
    # ``RegistrationRuntimeState`` attaches its flat fields from the group
    # dataclasses at import time (see ``registration_runtime``), so read this
    # one through ``getattr`` with an explicit ``str`` guard: a state double
    # that models only the fields it touches stays valid, and the access does
    # not depend on the ``TYPE_CHECKING`` mirror or on a ``Mock`` attribute
    # (which would be truthy).
    external_url = getattr(s, "otp_external_url", "")
    if isinstance(external_url, str) and external_url:
        # ``registration.otp_external_url_branch``: the validated OTP
        # transaction already finished on a callback/external URL (the
        # ``Email OTP continue`` step followed it), so POSTing
        # ``create_account`` next is what turb guards against -- it answers
        # ``invalid_auth_step`` for a transaction the server considers done.
        # Mark the create step acknowledged and let ``fetch_auth_session``
        # read the NextAuth session the callback established.
        _emit(_LOGGER, "  Create account: skipped, the OTP transaction already finished on an external URL")
        s.create_ok = True
        s.create_data = {"_external_url": external_url}
        r.think_stage("post_create_account")
        return
    if workflow._prime_about_you_page_enabled():
        workflow._prime_about_you_page()
    response = workflow._post_create_account_with_backoff()
    workflow._record_create_account_response(response)
    try:
        continue_kwargs: dict[str, Any] = {
            "referer": f"{s.auth_base}/about-you",
            "label": "Create account continue",
        }
        if getattr(r._follow_continue_url, "_supports_stop_on_chat_session", False) is True:
            continue_kwargs["stop_on_chat_session"] = True
        r._follow_continue_url(
            s.session,
            r._create_account_continue_url(s.create_data),
            s.base_headers,
            **continue_kwargs,
        )
        # Refresh the post-create checkpoint *after* the callback hop lands so
        # the stored cookie jar captures ``__Secure-next-auth.session-token``
        # rather than the pre-callback anonymous jar.
        if s.create_ok and not s.existing_account:
            workflow._persist_checkpoint(registration_checkpoint.SESSION_PENDING_STATE)
    except Exception as exc:  # broad-except: compat - the stage must not fail here
        _emit(_LOGGER, "  Create account continue transport warning: %s", describe_exception(exc))


def post_create_account_with_backoff(
    workflow: RegistrationWorkflow,
    *,
    sleep_fn: Callable[[float], bool] = cancellable_sleep,
) -> Any:
    """POST ``create_account``, retrying ``registration_disallowed`` per the backoff flag."""
    r = workflow.r
    s = workflow.runtime
    backoff_delays = workflow._create_account_disallowed_backoff_delays()
    response = None
    create_sentinel = None
    for attempt in range(len(backoff_delays) + 1):
        # Round 0 may consume a pre-minted bundle token; every retry round
        # must mint a genuinely fresh proof (see ``_issue_sentinel``).
        create_sentinel = workflow._issue_sentinel("oauth_create_account", force_fresh=attempt > 0)
        response = r.request_with_retry(
            s.session,
            "post",
            f"{s.auth_base}/api/accounts/create_account",
            label="Create account",
            json={"name": s.full_name, "birthdate": s.birthdate},
            headers=r._auth_request_headers(
                s.base_headers,
                did=s.device_id,
                referer=f"{s.auth_base}/about-you",
                origin=s.auth_base,
                sentinel_token=create_sentinel.token,
                sentinel_so_token=create_sentinel.so_token,
                # HAR 2026-10-23: the same page-level navigation id as
                # send-otp/validate, and a per-request invocation id.
                extra={"x-openai-document-navigation-id": s.document_navigation_id},
                flow_invocation_id=str(uuid.uuid4()),
            ),
            impersonate=r.auth_impersonate(),
        )
        if response.status_code == 200 or attempt >= len(backoff_delays):
            break
        body = ""
        try:
            body = json.dumps(r._json_or_raw(response, limit=600), ensure_ascii=False)
        except Exception:  # broad-except: compat
            body = str(getattr(response, "text", "") or "")[:600]
        if "registration_disallowed" not in body:
            break
        delay = backoff_delays[attempt]
        # ``emit``, not ``print``: this is P1-7's registered mechanism
        # marker, and a bare ``print`` only reaches the stdout mirror
        # (``backend_stdout.jsonl``) while the runbook's ``collect`` reads
        # ``sms_tool.log``.  ``emit`` feeds both channels from one call.
        _emit(
            _LOGGER,
            "  Create account temporarily disallowed; retrying in %ss with a fresh Sentinel proof (%s/%s)",
            delay,
            attempt + 1,
            len(backoff_delays),
        )
        if sleep_fn(delay):
            raise RegistrationCancelled()
    # The loop always runs at least once, so the type-checker can't infer
    # that ``response`` is bound here; name the invariant instead of
    # sprinkling Optional guards through the parsing block below.
    assert response is not None and create_sentinel is not None
    return response


def record_create_account_response(workflow: RegistrationWorkflow, response: Any) -> None:
    """Fold the ``create_account`` answer into the runtime state and dead-end ledger."""
    r = workflow.r
    s = workflow.runtime
    try:
        s.create_data = response.json()
    except (ValueError, TypeError):
        s.create_data = {"_raw": response.text[:300]}
    _emit(_LOGGER, "  Status: %s", response.status_code)
    # 600, not 300: ``user_already_exists`` carries a structured
    # ``userAlreadyExistsRecovery`` object past the 300-char cut, and that
    # object is the only place the server states the recovery action.
    # Measured 2026-09-14 -- the truncated line read
    # ``"action": "continue_to_`` with no way to see the rest.
    # A 200 keeps the same budget but spends it differently; see
    # ``_create_account_response_line``.
    _emit(
        _LOGGER,
        "  Response: %s",
        _create_account_response_line(response.status_code, s.create_data, r._sanitize_text),
    )
    s.create_ok = response.status_code == 200
    r.think_stage("post_create_account")
    s.existing_account = r._is_user_already_exists(s.create_data)
    if s.existing_account:
        workflow._mark_partial_registration()
    elif is_passwordless_signup_mismatch(s.create_data):
        # 🔴 The **second** code the server uses for "this address is already
        # registered", measured 2026-09-15 07:33:37 (run ``b93f598d``):
        # ``create_account`` answered 400 ``identity_provider_mismatch`` for
        # an address whose signup record used a non-password method.
        #
        # ``_is_user_already_exists`` only knows ``user_already_exists``, so
        # without this branch the address got **none** of the three
        # protections: no ``partial_registered`` state, no dead-end ledger
        # row, and the reported cause was classified ``unknown`` (advice
        # empty) -- so the next batch re-drove it and burned a fresh email
        # OTP to rediscover the same fact.
        #
        # 🔴 Deliberately **not** setting ``s.existing_account = True`` here.
        # That flag flips ``create_ok`` to ``True`` twenty lines below and
        # ``_create_account_error`` then returns ``""``, so the run would
        # blame whatever the re-login fallback last hit -- exactly the
        # mis-attribution ``registration_outcome._existing_account_error``
        # documents (three 09-06 addresses reported as
        # ``existing_login_otp_send_failed:429`` while the signup lane had
        # already answered).  Keeping the flag ``False`` preserves
        # ``create_account_failed:identity_provider_mismatch: …`` as the
        # reported cause while still taking the two protections we want.
        #
        # Zero risk of killing a fresh address: this code can only come back
        # from ``create_account`` on an address the server already has a
        # signup record for.
        workflow._mark_partial_registration(reason=PASSWORDLESS_SIGNUP_CODE)
    c = s.context
    if s.create_ok and not s.existing_account:
        s.session_recovery_started_at = _safe_int(time.time())
        workflow._persist_checkpoint(registration_checkpoint.SESSION_PENDING_STATE)
    if not s.create_ok and s.existing_account:
        # The server has stated this address is already registered.  Keep
        # ``create_ok`` true so the outcome wording stays
        # ``existing_account_user_already_exists:continue_to_login``.
        _emit(
            _LOGGER,
            "  Account already exists; the generated password is not evidence "
            "about this account (no stored credential is modified).",
        )
        s.create_ok = True
        s.password_unknown = True
        s.existing_account_password_known = bool(c is not None and (c.explicit_password or c.password_from_storage))


def mark_partial_registration(
    workflow: RegistrationWorkflow,
    *,
    reason: str = "user_already_exists",
    retry_guard_cls: Any = RegistrationRetryGuard,
) -> None:
    """Record the server's existence verdict as a permanent dead end."""
    s = workflow.runtime
    retry_guard_cls(workflow.config).mark_dead_end(s.username, reason=reason)
    _LOGGER.info(
        "Server reports existing account; registration_status=partial_registered",
        extra={"event": "registration_status_changed", "account_ref": account_reference(s.username)},
    )
    emit_event(
        {
            "domain": "registration",
            "operation": "registration",
            "stage": "registration_status_changed",
            "status": "running",
            "detail": "半注册",
            "registration_status": "partial_registered",
            "account_ref": account_reference(s.username),
            "run_id": current_run_id.get(),
        }
    )


def _is_registration_disallowed(create_data: Any) -> bool:
    """True when ``create_account`` failed specifically with ``registration_disallowed``."""
    if not isinstance(create_data, dict):
        return False
    error = create_data.get("error")
    if isinstance(error, dict) and str(error.get("code") or "").strip().lower() == "registration_disallowed":
        return True
    if isinstance(error, str) and "registration_disallowed" in error.lower():
        return True
    raw = create_data.get("_raw")
    return isinstance(raw, str) and "registration_disallowed" in raw.lower()


def _strip_prompt_query(url: str) -> str:
    """Remove ``prompt`` query params so reauthorize reuses OTP-verified cookies."""
    if _NATIVE_STRIP_PROMPT_QUERY is not None and isinstance(url, str):
        return _NATIVE_STRIP_PROMPT_QUERY(url)
    parsed = urlparse(str(url or "").strip())
    if not parsed.scheme or not parsed.hostname:
        return ""
    filtered = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "prompt"]
    return urlunparse(parsed._replace(query=urlencode(filtered)))


def _reauthorize_after_registration_disallowed(workflow: RegistrationWorkflow) -> bool:
    """Attempt one bounded reauthorize when ``create_account`` hit ``registration_disallowed``.

    Never replays a previous OAuth code: asks NextAuth for a fresh authorize URL,
    drops ``prompt`` so the OTP-verified auth cookies can finish callback handoff,
    and hands the URL to ``_follow_continue_url`` (which resolves workspace/account
    interstitials).  Returns True when a callback hop was executed.
    """
    r = workflow.r
    s = workflow.runtime
    if getattr(s, "_disallowed_reauthorize_tried", False):
        return False
    chat_base = str(getattr(s, "chat_base", "") or "").strip()
    auth_base = str(getattr(s, "auth_base", "") or "").strip()
    if not chat_base or not auth_base or not callable(getattr(r, "nextauth_headers", None)):
        return False
    setattr(s, "_disallowed_reauthorize_tried", True)
    _emit(_LOGGER, "  Attempting limited reauthorize after registration_disallowed...")
    try:
        csrf_headers = r.nextauth_headers(
            s.device_id,
            session_id=getattr(s, "session_logging_id", ""),
            referer=f"{chat_base}/",
            origin=chat_base,
        )
        csrf_resp = r.request_with_retry(
            s.session,
            "get",
            f"{chat_base}/api/auth/csrf",
            label="Reauthorize csrf",
            headers=csrf_headers,
            impersonate=r.auth_impersonate(),
            attempts=1,
        )
        csrf_payload = r._json_or_raw(csrf_resp, limit=400)
        csrf_token = (
            str(csrf_payload.get("csrfToken") or "").strip() if isinstance(csrf_payload, dict) else ""
        ) or str(getattr(s, "csrf_token", "") or "").strip()
        if not csrf_token:
            return False
        signin_url = f"{chat_base}/api/auth/signin/openai"
        username = str(getattr(s, "username", "") or "").strip()
        if username:
            signin_url = f"{signin_url}?login_hint={quote(username, safe='')}"
        signin_headers = {**csrf_headers, "Content-Type": "application/x-www-form-urlencoded"}
        signin_resp = r.request_with_retry(
            s.session,
            "post",
            signin_url,
            label="Reauthorize signin",
            data={"csrfToken": csrf_token, "callbackUrl": f"{chat_base}/", "json": "true"},
            headers=signin_headers,
            impersonate=r.auth_impersonate(),
            attempts=1,
        )
        signin_payload = r._json_or_raw(signin_resp, limit=500)
        raw_authorize = str(signin_payload.get("url") or "").strip() if isinstance(signin_payload, dict) else ""
        cleaned_authorize = _strip_prompt_query(raw_authorize)
        if not cleaned_authorize:
            return False
        allowed_hosts = {host.lower() for base in (auth_base, chat_base) for host in [urlparse(base).hostname] if host}
        if (urlparse(cleaned_authorize).hostname or "").lower() not in allowed_hosts:
            return False
        r._follow_continue_url(
            s.session,
            cleaned_authorize,
            s.base_headers,
            referer=f"{chat_base}/",
            label="Reauthorize after registration_disallowed",
        )
        return True
    except (
        curl_requests.errors.RequestsError,
        OSError,
        TimeoutError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
    ) as exc:
        _emit(_LOGGER, "  Limited reauthorize after registration_disallowed warning: %s", describe_exception(exc))
        return False


def _recover_created_account_session(workflow: RegistrationWorkflow) -> None:
    """Break the cookieless ``auth_session_pending`` retry loop on newly created accounts.

    When ``create_account`` succeeded (``create_ok=True``) but the callback hop
    failed to land ``__Secure-next-auth.session-token``, polling ``/api/auth/session``
    with the anonymous jar returns an empty 200 every time. First replay the saved
    ``continue_url`` once; if the jar is still anonymous and the mailbox is live,
    establish a fresh session via the existing-account email-OTP lane.
    """
    r = workflow.r
    s = workflow.runtime
    if s.access_token or s.existing_account or not s.create_ok:
        return
    if registration_checkpoint.has_nextauth_session_cookie(s.session):
        if not getattr(s, "_session_cookie_retry_tried", False):
            setattr(s, "_session_cookie_retry_tried", True)
            _emit(_LOGGER, "  NextAuth cookie present but accessToken empty; retrying auth session once...")
            cancellable_sleep(1.5)
            try:
                s.auth_session = r._fetch_auth_session(s.session, s.chat_base, s.base_headers)
                s.auth_body = s.auth_session.get("body") or {}
                s.access_token = r._auth_session_access_token(s.auth_body)
                if s.access_token:
                    _emit(_LOGGER, "  Recovered ChatGPT session on auth-session retry")
            except (
                curl_requests.errors.RequestsError,
                OSError,
                TimeoutError,
                RuntimeError,
                ValueError,
                TypeError,
            ) as exc:
                _emit(_LOGGER, "  Auth-session retry warning: %s", describe_exception(exc))
        return

    continue_url = str(r._create_account_continue_url(s.create_data) or "").strip()
    if continue_url and not getattr(s, "_continue_url_recovery_tried", False):
        setattr(s, "_continue_url_recovery_tried", True)
        _emit(_LOGGER, "  NextAuth session cookie missing; replaying create-account callback once...")
        try:
            r._follow_continue_url(
                s.session,
                continue_url,
                s.base_headers,
                referer=f"{s.auth_base}/about-you",
                label="Recover create account continue",
            )
            s.auth_session = r._fetch_auth_session(s.session, s.chat_base, s.base_headers)
            s.auth_body = s.auth_session.get("body") or {}
            s.access_token = r._auth_session_access_token(s.auth_body)
            if s.access_token:
                _emit(_LOGGER, "  Recovered ChatGPT session after callback replay")
                return
        except (
            curl_requests.errors.RequestsError,
            OSError,
            TimeoutError,
            RuntimeError,
            ValueError,
            TypeError,
        ) as exc:
            _emit(_LOGGER, "  Callback replay recovery warning: %s", describe_exception(exc))

    if (
        not s.access_token
        and not registration_checkpoint.has_nextauth_session_cookie(s.session)
        and s.mailbox is not None
        and s.username
        and not getattr(s, "_created_account_relogin_tried", False)
        and callable(getattr(r, "_login_existing_account_with_email_otp", None))
    ):
        setattr(s, "_created_account_relogin_tried", True)
        _emit(_LOGGER, "  Created account still lacks NextAuth cookie; recovering session via email OTP login...")
        login_session = _new_registration_session(proxy=s.proxy or "")
        adopted = False
        workflow._install_edge_challenge_hook(login_session)
        r._set_oai_did_cookie(login_session, s.device_id)
        try:
            recovered = r._login_existing_account_with_email_otp(
                session=login_session,
                username=s.username,
                mailbox=s.mailbox,
                did=s.device_id,
                session_logging_id=s.session_logging_id,
                auth_base=s.auth_base,
                chat_base=s.chat_base,
                base_headers=s.base_headers,
                csrf_token=s.csrf_token,
                proxy=s.proxy,
                sentinel_token=s.sentinel_token,
                sentinel_so_token=s.sentinel_so_token,
                password=_login_probe_password(s),
                totp_secret=r._stored_registration_totp(s.username),
                allow_passwordless=True,
            )
        except (
            curl_requests.errors.RequestsError,
            OSError,
            TimeoutError,
            RuntimeError,
            ValueError,
            TypeError,
        ) as exc:
            _emit(_LOGGER, "  Created-account email OTP recovery warning: %s", describe_exception(exc))
            with contextlib.suppress(Exception):
                login_session.close()
            return
        try:
            if isinstance(recovered, dict) and recovered.get("ok"):
                s.auth_session = r._fetch_auth_session(login_session, s.chat_base, s.base_headers)
                s.auth_body = s.auth_session.get("body") or {}
                s.access_token = r._auth_session_access_token(s.auth_body)
                if s.access_token:
                    s.login_session = s.session
                    s.session = login_session
                    adopted = True
                    _emit(_LOGGER, "  Recovered created-account session via email OTP login")
            elif isinstance(recovered, dict) and recovered.get("error"):
                # Carry the recovery lane's own cause: without it ``_registration_outcome``
                # reports the generic ``missing_auth_session_access_token``, which the
                # retry policy reads as retryable and re-runs in the same batch.
                s.existing_login_error = r._sanitize_text(str(recovered.get("error") or ""))
                _emit(_LOGGER, "  Created-account session recovery failed: %s", s.existing_login_error)
        finally:
            if not adopted:
                with contextlib.suppress(Exception):
                    login_session.close()


def fetch_auth_session(
    workflow: RegistrationWorkflow,
    *,
    retry_guard_cls: Any = RegistrationRetryGuard,
) -> None:
    r = workflow.r
    s = workflow.runtime
    s.auth_session = r._fetch_auth_session(s.session, s.chat_base, s.base_headers)
    s.auth_body = s.auth_session.get("body") or {}
    s.access_token = r._auth_session_access_token(s.auth_body)
    if (
        not s.access_token
        and not s.existing_account
        and not s.create_ok
        and _is_registration_disallowed(s.create_data)
        and _reauthorize_after_registration_disallowed(workflow)
    ):
        s.auth_session = r._fetch_auth_session(s.session, s.chat_base, s.base_headers)
        s.auth_body = s.auth_session.get("body") or {}
        s.access_token = r._auth_session_access_token(s.auth_body)
        if s.access_token:
            s.create_ok = True
            _emit(_LOGGER, "  Recovered ChatGPT session via limited reauthorize after registration_disallowed")
    if not s.access_token and not s.existing_account and getattr(s, "create_ok", False):
        _recover_created_account_session(workflow)
    workflow._persist_checkpoint(
        "at_probe_pending" if s.access_token else registration_checkpoint.SESSION_PENDING_STATE
    )
    if not s.existing_account or s.access_token:
        return
    _emit(
        _LOGGER,
        "  Existing account has no ChatGPT session yet; probing the login method before spending an email code...",
    )
    s.login_session = _new_registration_session(proxy=s.proxy or "")
    workflow._install_edge_challenge_hook(s.login_session)
    r._set_oai_did_cookie(s.login_session, s.device_id)
    try:
        existing_login = r._login_existing_account_with_email_otp(
            session=s.login_session,
            username=s.username,
            mailbox=s.mailbox,
            did=s.device_id,
            session_logging_id=s.session_logging_id,
            auth_base=s.auth_base,
            chat_base=s.chat_base,
            base_headers=s.base_headers,
            csrf_token=s.csrf_token,
            proxy=s.proxy,
            sentinel_token=s.sentinel_token,
            sentinel_so_token=s.sentinel_so_token,
            # The probe can only *offer* the password step; a login still
            # needs a password to submit.  ``_login_probe_password`` owns
            # the "is it this account's own password?" decision.
            password=_login_probe_password(s),
            # A password login is followed by the account's *own* MFA
            # challenge, so the secret has to come along or the lane can
            # only answer ``existing_login_totp_secret_missing``.  Nothing
            # has been enrolled in this run yet, so read it from storage.
            totp_secret=r._stored_registration_totp(s.username),
            # ``existing_account`` is only ever set by the
            # ``user_already_exists`` answer, and for that address the
            # passwordless lane is a measured dead end (5/5 landings on the
            # signup profile step, 0 sessions).  So an inconclusive probe
            # must not fall back to it either.
            allow_passwordless=not s.existing_account,
        )
    except Exception as exc:  # broad-except: compat
        existing_login = {"ok": False, "error": f"existing_login_transport:{exc}"}
    if not existing_login.get("ok"):
        s.existing_login_error = r._sanitize_text(existing_login.get("error") or "unknown")
        _emit(_LOGGER, "  Existing account login failed: %s", s.existing_login_error)
        if _is_existing_login_dead_end_error(existing_login.get("error")):
            try:
                retry_guard_cls(workflow.config).mark_dead_end(
                    s.username,
                    reason="user_already_exists",
                    error=str(s.existing_login_error),
                )
            except Exception as exc:  # broad-except: compat
                _emit(_LOGGER, "  Dead-end bookkeeping warning: %s", describe_exception(exc))
        return
    s.auth_session = r._fetch_auth_session(s.login_session, s.chat_base, s.base_headers)
    s.auth_body = s.auth_session.get("body") or {}
    s.access_token = r._auth_session_access_token(s.auth_body)
    workflow._persist_checkpoint("at_probe_pending")
    if s.access_token:
        old_session = s.session
        s.session = s.login_session
        s.login_session = old_session


def probe_access_token(workflow: RegistrationWorkflow) -> None:
    r = workflow.r
    s = workflow.runtime
    if not s.access_token:
        return
    r.think_stage("pre_at_probe")
    probe_kwargs: dict[str, Any] = {"proxy": s.proxy, "cfg": workflow.config}
    if s.session is not None:
        probe_kwargs["session"] = s.session
    s.at_probe = r._probe_registration_access_token(
        s.access_token,
        s.auth_body,
        **probe_kwargs,
    )
    _emit(_LOGGER, "  Access token probe: HTTP %s", s.at_probe.get("status_code") or "unknown")
    if s.at_probe.get("status_code") == 200 and not _warmup.warmup_enabled(workflow.config):
        _warmup.prefetch_accounts_check_on_warm_session(workflow)
    workflow._persist_checkpoint(
        "at_probe_complete" if s.at_probe.get("status_code") == 200 else "at_probe_transport_unknown"
    )
