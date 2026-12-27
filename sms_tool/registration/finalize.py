"""Result-assembly and credential-enrollment stages of the registration workflow.

Extracted from ``registration_handlers.RegistrationWorkflow``
(2026-09-19, P1 split): that module was the god-object holding HTTP calls,
the state machine, checkpointing, 2FA, result assembly and progress
printing in one 1700-line class.  The three methods here --
``obtain_oauth_refresh_token``, ``enroll_totp`` and ``finalize`` -- are
moved verbatim as module-level functions that take the workflow instance as
their first parameter, named ``workflow`` and annotated with
``RegistrationWorkflow`` under ``TYPE_CHECKING``; the class keeps thin
delegates so no caller changes.
Delayed imports inside the bodies are kept exactly as they were (they
guard against import cycles), so behaviour is unchanged.
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from ..proxy import entry as _proxy_entry
from . import checkpoint as registration_checkpoint
from ..observability import token_telemetry as _token_telemetry
from ..transport.auth_headers import current_auth_fingerprint
from ..codex.oauth import collect_codex_oauth_tokens
from ..observability.operator_output import emit as _emit
from .outcome import needs_manual_session_recovery
from .result import build_registration_result, record_failed_mailbox_purchase
from .retry_guard import RegistrationRetryGuard
from .state import RegistrationState
from ..kernel.sanitizer import describe_exception

if TYPE_CHECKING:  # pragma: no cover - import cycle guard for type checkers only
    from .state import RegistrationWorkflow

_LOGGER = logging.getLogger(__name__)


def obtain_oauth_refresh_token(workflow: RegistrationWorkflow) -> None:
    """Collect OAuth tokens while this run's session is still live (opt-in).

    **Refresh tokens are not produced here for a fresh email account.** The
    only supported RT path for an account created by this lane is the
    **add-phone** flow, which lives in the separate one-click SMS lane
    (``phone_registration`` / ``phone_reuse``). This helper collects Codex
    OAuth access/id tokens for recovery and eagerly exchanges a callback
    ``code`` when the redirect already carries one; it does not turn an
    email-only signup into an RT holder. Keep it default-off and do not flip
    it expecting RT coverage -- measure whatever the exchange actually
    returns.

    **Opt-in** (``registration.obtain_refresh_token``, default off) because
    the email lane is deliberately AT-only: OAuth recovery has its own entry
    points, and pulling it in here used to add hidden dependencies.

    Cost is near zero **when the session is live**, which is why the helper
    is placed here: ``collect_codex_oauth_tokens`` follows the OAuth
    authorize URL first and, when the redirect already carries a callback
    ``code``, exchanges it immediately -- no login stage, no email code
    (pinned by ``tests/registration/test_codex_oauth.py::LiveSessionShortCircuitTests``;
    before that test existed this was only a code read, and the one
    codex_oauth run in the logs took the ``email_otp`` path because it ran
    on an already-dead session).  A dead session is the expensive case, and
    that is precisely what this placement avoids.  Hence
    ``force_email_otp_login=False``: forcing it would pay the code this is
    meant to save.

    Whether it was actually free is recoverable from the log line below:
    ``collect_codex_oauth_tokens`` tags its result with ``login_stage``
    (``live_session`` = the short circuit fired and no code was paid;
    ``login_required`` = the login stage machine ran, so a code was -- and
    on a failure, was wasted).  Without that tag ``mode`` is the same on
    every branch, so "the switch is on and every account still burned a
    code" would be indistinguishable from "the switch is on and it worked".

    Never raises and never touches ``s.success``/``s.error`` -- a failure is
    only recorded on ``s.oauth_result``.
    """
    r = workflow.r
    s = workflow.runtime
    if not workflow._obtain_refresh_token_enabled():
        return
    if not (s.success and s.access_token):
        return

    try:
        s.oauth_result = (
            collect_codex_oauth_tokens(
                data={
                    "email": s.username,
                    "cookie_header": s.auth_session.get("cookie_header", ""),
                    "access_token": s.access_token,
                    "device_id": s.device_id,
                },
                session=s.session,
                proxy=s.proxy or None,
                force_email_otp_login=False,
            )
            or {}
        )
    except Exception as exc:  # broad-except: compat
        s.oauth_result = {
            "ok": False,
            "mode": "codex_oauth_pkce",
            "error": r._sanitize_text(exc),
        }
    if s.oauth_result.get("ok"):
        _raw_tokens: object = s.oauth_result.get("tokens")
        tokens = _raw_tokens if isinstance(_raw_tokens, dict) else {}
        # Only the refresh token is taken.  The Codex OAuth access token is
        # scoped to the Codex client, so it is *not* a substitute for this
        # run's ChatGPT web AT -- the one just probed, and the one the
        # persisted ``access_token`` has to stay.
        s.oauth_refresh_token = str(tokens.get("refresh_token") or s.oauth_refresh_token or "").strip()
    _emit(
        _LOGGER,
        "  OAuth refresh token: %s refresh_token_status=%s",
        r._oauth_result_summary(s.oauth_result),
        "oauth_present" if s.oauth_refresh_token else "no_rt",
    )


def enroll_totp(workflow: RegistrationWorkflow) -> None:
    # Delayed import: registration_handlers imports this module, so the
    # helper it still owns has to be fetched here, not at module top.
    from .handlers import _login_probe_password

    r = workflow.r
    s = workflow.runtime
    if not (s.success and s.access_token and s.mailbox):
        return
    if not workflow.enroll_2fa:
        _emit(_LOGGER, "  [2FA] Enrollment disabled (--no-2fa)")
        return

    def poll_reauth_otp(email: str, issued_after_unix: int = 0, timeout: int = 120, **kwargs: Any) -> str:
        return s.mailbox_service.poll_otp(
            s.mailbox,
            subject_keyword=r.otp_poll.subject_keywords,
            timeout=int(timeout or 120),
            issued_after_unix=issued_after_unix,
            proxy=s.proxy,
            excluded_otps=kwargs.get("excluded_otps") or ({s.email_code} if s.email_code else set()),
        )

    def reauth_existing_account() -> str:
        # Same lane as ``fetch_auth_session``, so it needs the same two
        # inputs.  Without the password the probe's positive verdict has
        # nothing to submit and the re-auth can only answer
        # ``password_required``; without the TOTP secret a password login
        # cannot clear the account's own MFA challenge.  The secret is read
        # from storage because enrollment is exactly what has not happened
        # yet in this run.
        login = r._login_existing_account_with_email_otp(
            session=s.session,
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
            totp_secret=str(s.totp_secret or "") or r._stored_registration_totp(s.username),
            allow_passwordless=not s.existing_account,
        )
        if not login.get("ok"):
            raise RuntimeError(str(login.get("error") or "existing_account_reauth_failed"))
        auth_session = r._fetch_auth_session(s.session, s.chat_base, s.base_headers)
        auth_body = auth_session.get("body") if isinstance(auth_session, dict) else {}
        refreshed_token = str(r._auth_session_access_token(auth_body or {}) or "").strip()
        if not refreshed_token:
            raise RuntimeError("existing_account_reauth_missing_access_token")
        return refreshed_token

    try:
        from ..accounts.account_2fa import setup_totp_2fa

        setup_kwargs: dict[str, Any] = {
            "session": s.session,
            "email": s.username,
            "access_token": s.access_token,
            "did": s.device_id,
            "base_headers": s.base_headers,
            "poll_otp_fn": poll_reauth_otp,
            "excluded_otps": {s.email_code} if s.email_code else set(),
            "reauth_login_fn": reauth_existing_account,
        }
        if not s.existing_account:
            setup_kwargs["skip_mfa_info_probes"] = True
        s.twofa_result = setup_totp_2fa(**setup_kwargs)
        if s.twofa_result.get("ok"):
            s.totp_secret = s.twofa_result.get("totp_secret", "")
            s.access_token = s.twofa_result.get("access_token") or s.access_token
            if s.totp_secret:
                persist_fn = getattr(workflow, "_persist_checkpoint", None)
                if callable(persist_fn):
                    persist_fn("at_probe_complete")
            _emit(_LOGGER, "  [2FA] TOTP enrolled")
        else:
            _emit(
                _LOGGER,
                "  [2FA] Enrollment skipped: %s",
                r._sanitize_text(s.twofa_result.get("error", "unknown")),
            )
    except ImportError as exc:
        s.twofa_result = {"ok": False, "error": f"pyotp_missing:{exc}"}
        _emit(_LOGGER, "  [2FA] pyotp not installed")
    except Exception as exc:
        s.twofa_result = {"ok": False, "error": str(exc)}
        _emit(_LOGGER, "  [2FA] Setup failed: %s", describe_exception(exc))


def _sentinel_version() -> str:
    from ..sentinel.bundle import sentinel_version

    return sentinel_version()


def populate_failure_audit_fields(workflow: RegistrationWorkflow, result: dict[str, Any]) -> None:
    """Fill fingerprint, country, and Sentinel version on early-abort results for audit slicing."""
    if not str(result.get("auth_fingerprint_profile") or "").strip():
        fp = current_auth_fingerprint()
        if isinstance(fp, dict) and fp.get("impersonate"):
            result["auth_fingerprint_profile"] = str(fp["impersonate"])
    if not str(result.get("registration_country") or "").strip():
        proxy = workflow.runtime.proxy or getattr(workflow, "input_proxy", "")
        country = _proxy_entry.infer_proxy_country(proxy) if proxy else ""
        if country:
            result["registration_country"] = country
    if not str(result.get("sentinel_version") or "").strip():
        result["sentinel_version"] = _sentinel_version()


def _set_password_after_otp_fallback(workflow: RegistrationWorkflow) -> str:
    """Set the password on an OTP-fallback account and return it ("" on failure)."""
    from ..accounts.password_set import PasswordSetRequest, set_account_password_one

    s = workflow.runtime
    if not (getattr(s, "password_fallback_after_otp", False) is True and s.success and not s.existing_account):
        return ""
    email = str(s.username or "").strip().lower()
    mailbox = dict(workflow.r._mailbox_snapshot(s.mailbox) or {})
    mailbox["email"] = email
    otp_timeout = s.email_cfg.get("otp_timeout") if isinstance(s.email_cfg, dict) else None
    timeout_value = int(otp_timeout) if isinstance(otp_timeout, (int, float)) and otp_timeout > 0 else 300
    request = PasswordSetRequest(workers=1, force=True, proxy=str(s.proxy or "") or None, otp_timeout=timeout_value)
    new_password = s.password or ""
    try:
        outcome = set_account_password_one(mailbox, request, password=new_password or None)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
        _emit(_LOGGER, "  [Password] fallback password-set raised: %s", describe_exception(exc))
        s.registration_warning = _append_warning(s.registration_warning, "password_set_after_fallback_error")
        return ""
    if outcome.get("ok"):
        _emit(_LOGGER, "  [Password] fallback password set via %s", outcome.get("mode", "reset"))
        return new_password
    error = str(outcome.get("error") or "password_set_failed")[:120]
    _emit(_LOGGER, "  [Password] fallback password-set failed: %s", error)
    s.registration_warning = _append_warning(s.registration_warning, f"password_set_after_fallback_failed:{error}")
    return ""


def _append_warning(existing: str, addition: str) -> str:
    existing = str(existing or "").strip()
    return f"{existing},{addition}" if existing else addition


def finalize(workflow: RegistrationWorkflow) -> dict[str, Any]:
    r = workflow.r
    s = workflow.runtime
    resolved_password = _set_password_after_otp_fallback(workflow)
    if resolved_password:
        s.password = resolved_password
        s.password_unknown = False

    fingerprint = current_auth_fingerprint()
    token_telemetry = _token_telemetry.access_token_telemetry(s.access_token)
    from ..accounts.account_identity import create_registration_identity, complete_registration_identity

    _raw_pool_index = workflow.proxy_metadata.get("pool_index")
    pool_index = -1 if _raw_pool_index in (None, "") else int(_raw_pool_index)
    identity_context = complete_registration_identity(
        create_registration_identity(
            s.proxy,
            pool_index=pool_index,
            fingerprint_key=str(fingerprint.get("impersonate") or ""),
            device_id=s.device_id,
            auth_session_logging_id=s.session_logging_id,
            config=workflow.config,
        ),
        device_id=s.device_id,
        auth_session_logging_id=s.session_logging_id,
    )
    geo_meta = workflow._fingerprint_geo_metadata()
    result = build_registration_result(
        success=s.success,
        registration_mode=s.registration_mode,
        registration_state="active"
        if s.success
        else (
            "partial_registered"
            if s.existing_account
            else ("terminal" if "account_deactivated" in s.error else "failed")
        ),
        email=s.username,
        error=s.error,
        register_method="email" if s.registration_mode != "phone" else "phone",
        session_type="at_only" if s.registration_mode == "at_only" else "web",
        password="" if s.password_unknown else s.password,
        name=s.full_name,
        birthdate=s.birthdate,
        access_token=s.access_token or "",
        id_token=s.id_token,
        auth_session=s.auth_body,
        cookie_header=s.auth_session.get("cookie_header", ""),
        device_id=s.device_id,
        identity_context=identity_context,
        auth_fingerprint_profile=str(fingerprint.get("impersonate") or ""),
        response={
            "register": s.reg_data,
            "email_otp": s.otp_data,
            "create_account": s.create_data,
            "auth_session": s.auth_body,
            "codex_oauth": r._oauth_result_summary(s.oauth_result),
            "access_token_probe": s.at_probe,
        },
        quota_status=s.at_probe.get("quota_status", ""),
        totp_secret=s.totp_secret or "",
        twofa_enrollment=s.twofa_result or {"ok": False, "reason": "skipped"},
        registration_success_basis="at_http_200" if s.success else "",
        registration_country=_proxy_entry.resolve_registration_country(
            s.proxy,
            measured_country=str(geo_meta.get("exit_country") or ""),
            affinity_country=str(
                identity_context.get("geo_country")
                or (identity_context.get("proxy_affinity") or {}).get("country")
                or ""
            ),
        ),
        registration_warning=s.registration_warning,
        post_registration_ready=s.post_registration_ready,
        mailbox_snapshot=r._mailbox_snapshot(s.mailbox),
        proxy_audit=workflow.proxy_metadata,
        fingerprint_geo_audit=geo_meta,
        device_identity=getattr(workflow, "device_identity", {}),
        extra={
            "registration_driver": "protocol",
            "oauth_refresh_token": s.oauth_refresh_token,
            "refresh_token_status": "oauth_present" if s.oauth_refresh_token else "no_rt",
            "quota": {
                "status": s.at_probe.get("quota_status", ""),
                "updated_at": int(time.time()),
                "last_result": s.at_probe,
            }
            if s.at_probe
            else {},
            "totp_enrolled": bool(s.totp_secret) or bool(s.twofa_result.get("already_enrolled")),
            "twofa_enrolled_at": int(time.time()) if (s.totp_secret or s.twofa_result.get("already_enrolled")) else 0,
            "access_token_telemetry": token_telemetry,
            "sentinel_version": _sentinel_version(),
            "auth_session_logging_id": s.session_logging_id,
            "timing": r._timing_summary(),
            # 方案 B（2026-09-16）：把「已创建但无 session 且无密码」的账号从普通
            # 失败里分出来。判据只有 ``needs_manual_session_recovery`` 一个 owner，
            # ``_abort_result`` 那条装配路径走的是同一个函数。
            # ⚠️ 这个键必须同时在 ``store/accounts.record_registration_audit`` 的
            # ``detail`` **封闭白名单**里，否则审计表写不进去 —— 09-15 前
            # ``existing_login`` 在 4377 行里出现 0 次就是这个原因。
            "needs_manual_session_recovery": needs_manual_session_recovery(
                success=s.success,
                access_token=s.access_token,
                existing_account=s.existing_account,
                existing_account_password_known=s.existing_account_password_known,
            ),
        },
    )
    if resolved_password and s.access_token:
        # Persist the password into SQLite/session JSON before the command layer
        # builds session_data from the DB (commands/registration_persist.py).
        try:
            payload = dict(
                registration_checkpoint.build_checkpoint_payload(s, lambda: workflow.r._mailbox_snapshot(s.mailbox))
            )
            payload["password"] = resolved_password
            payload["password_unknown"] = False
            workflow.persistence.upsert_account(payload, runtime_config=workflow.config)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError) as exc:
            _emit(_LOGGER, "  [Password] fallback password persistence warning: %s", describe_exception(exc))
    if workflow.post_process_result is not None:
        result = workflow.post_process_result(result)
    if s.success and s.existing_account:
        RegistrationRetryGuard(workflow.config).record(s.username, success=True)
    workflow.machine.transition(RegistrationState.COMPLETED)
    if s.create_ok and not s.existing_account and not s.access_token:
        workflow._persist_checkpoint(registration_checkpoint.SESSION_PENDING_STATE)
        _emit(_LOGGER, "  [Checkpoint] Retaining created-account session; retry will not repeat signup or OTP")
    elif r._retain_registration_checkpoint(s.success, s.access_token, s.at_probe):
        _emit(_LOGGER, "  [Checkpoint] Retaining post-create state for AT probe retry")
    else:
        try:
            workflow.persistence.clear_checkpoint(s.username, runtime_config=workflow.config)
        except Exception:  # broad-except: compat
            pass
    if not s.success:
        # A failed run must not cost a second mailbox: keep the purchased one in
        # ``runtime/mailbox_reclaim.txt`` so the retry is
        # ``--mailbox-file runtime/mailbox_reclaim.txt`` and buys nothing.
        record_failed_mailbox_purchase(workflow, result)
    result["registration_machine"] = workflow.machine.snapshot()
    return result
