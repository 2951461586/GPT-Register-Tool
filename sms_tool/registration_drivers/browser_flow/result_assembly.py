"""Final browser-registration assembly, persistence and error mapping.

Split out of :mod:`.orchestrator` (2026-12-31) together with
:mod:`.post_totp_session`; ``orchestrator`` keeps a forwarder for every
function here."""

from __future__ import annotations


import logging
import time

# Same channel as ``orchestrator`` on purpose: the split moved bodies, not the
# log channel operators and ``assertLogs`` filter on.
logger = logging.getLogger("sms_tool.registration_drivers.browser_flow.orchestrator")

# Cross-module calls go through the defining module's namespace (no
# from-import copies). A from-import binds the function object into THIS
# module's globals, so patching the source module would silently miss these
# call sites -- the exact "patch failure surface" the 2026-09-05 split had to
# patch around with tests/browser_flow_patch.py. Module attribute access makes
# the source module the only place a patch can land.
from . import decisions, dom_fields, recovery, session

from ...registration import outcome as registration_outcome
from ...registration import result as registration_result
from ...proxy.entry import redact_proxy_text
from ...registration.state import RegistrationState, RegistrationStateMachine
from ..base import BrowserRegistrationError, driver_capabilities
from collections.abc import Mapping
from typing import Any

_GOTO_FAIL_FAST_MARKERS = (
    "err_tunnel_connection_failed",
    "err_proxy_connection_failed",
    "connect tunnel failed",
    # Chromium's own connect timeout on the cloud container/proxy leg; an
    # in-place wait_until retry keeps the same dead exit (21:01 batch 0/4).
    "err_timed_out",
    "err_connection_timed_out",
)


def _orch():
    """The orchestrator module, resolved at call time.

    The split moved bodies, not the patch surface: every orchestrator-level
    helper this module calls goes through here so ``patch.object(orchestrator,
    "<name>")`` still intercepts the call.
    """
    from . import orchestrator

    return orchestrator


def _assemble_final_browser_result(
    *,
    page: Any,
    driver_name: str,
    email: str,
    password: str | None,
    password_used: bool,
    full_name: str,
    birthdate: str,
    device_id: str,
    account_key: str,
    browser_identity: dict[str, Any],
    browser_profile: Mapping[str, Any],
    browser_geo: Mapping[str, Any] | None,
    browser_geo_enabled: bool,
    geo_audit: dict[str, Any],
    proxy: str | None,
    proxy_metadata: Mapping[str, Any] | None,
    config: Mapping[str, Any],
    mailbox: Any,
    success: bool,
    error: str,
    warning: str,
    probe: dict[str, Any],
    at_probe_pending: bool,
    access_token: str,
    auth_body: Any,
    session_info: Mapping[str, Any],
    cookie_header: str,
    twofa_result: Mapping[str, Any],
    totp_secret: str,
    final_gate_extra: Mapping[str, Any],
) -> dict[str, Any]:
    identity_context, auth_fingerprint_profile = _orch()._build_browser_identity_context(
        proxy=proxy,
        proxy_metadata=proxy_metadata,
        device_id=device_id,
        account_key=account_key,
        browser_identity=browser_identity,
        browser_profile=browser_profile,
        browser_geo=browser_geo,
        browser_geo_enabled=browser_geo_enabled,
        config=config,
    )
    registration_state, registration_success_basis = decisions.registration_state_and_basis(success, at_probe_pending)
    result = registration_result.build_registration_result(
        success=success,
        registration_mode="browser",
        registration_state=registration_state,
        email=email,
        error=dom_fields._safe_text(error),
        password=(password or "") if password_used else "",
        name=full_name,
        birthdate=birthdate,
        access_token=access_token,
        id_token=session_info.get("id_token", ""),
        auth_session=auth_body,
        cookie_header=cookie_header,
        device_id=device_id,
        identity_context=identity_context,
        auth_fingerprint_profile=auth_fingerprint_profile,
        response={"auth_session": auth_body, "access_token_probe": probe},
        quota_status=probe.get("quota_status", ""),
        totp_secret=totp_secret,
        twofa_enrollment=twofa_result,
        registration_success_basis=registration_success_basis,
        registration_country=_orch()._browser_registration_country(proxy, geo_audit, browser_geo, identity_context),
        registration_warning=dom_fields._safe_text(warning),
        post_registration_ready=success,
        mailbox_snapshot=registration_outcome._mailbox_snapshot(mailbox),
        fingerprint_geo_audit=geo_audit,
        extra={
            "registration_driver": driver_name,
            "access_token_probe": probe,
            "browser_diagnostics": session._browser_diagnostics(page, driver_name),
            "proxy_audit": session._safe_proxy_audit(proxy_metadata),
            "driver_capabilities": driver_capabilities(driver_name),
            **final_gate_extra,
        },
    )
    return result


def _finalize_browser_registration(
    *,
    page: Any,
    browser: Any,
    machine: RegistrationStateMachine,
    driver_name: str,
    email: str,
    password: str | None,
    password_used: bool,
    full_name: str,
    birthdate: str,
    device_id: str,
    account_key: str,
    browser_identity: dict[str, Any],
    browser_profile: Mapping[str, Any],
    browser_geo: Mapping[str, Any] | None,
    browser_geo_enabled: bool,
    geo_audit: dict[str, Any],
    chat_base: str,
    auth_base: str,
    start_url: str,
    timeout: int,
    otp_timeout: int,
    proxy: str | None,
    proxy_metadata: Mapping[str, Any] | None,
    config: Mapping[str, Any],
    enroll_2fa: bool,
    probe_fn: Any,
    mailbox: Any,
    mailbox_service: Any,
    run_started_mono: float | None = None,
) -> dict[str, Any]:
    machine.transition(RegistrationState.AUTH_SESSION)
    session_info = session._session_payload(
        browser,
        chat_base,
        email,
        timeout_seconds=recovery.stage_timeout(config, "auth_session", timeout, minimum=15, maximum=120),
    )
    auth_body = session_info["body"]
    access_token = session_info["access_token"]
    machine.transition(RegistrationState.ACCESS_TOKEN_PROBE)
    success, error, warning, probe = _orch()._probe_browser_registration_token(
        browser,
        access_token,
        auth_body,
        proxy=proxy,
        config=config,
        enroll_2fa=enroll_2fa,
        probe_fn=probe_fn,
        timeout=timeout,
    )
    at_probe_pending = recovery.probe_pending(access_token, probe, success)
    pre_refresh_at = access_token
    access_token, auth_body, cookie_header, warning, twofa_result, totp_secret = _orch()._enroll_and_refresh_post_totp(
        page=page,
        browser=browser,
        machine=machine,
        driver_name=driver_name,
        email=email,
        mailbox=mailbox,
        mailbox_service=mailbox_service,
        password=password,
        password_used=password_used,
        device_id=device_id,
        proxy=proxy,
        chat_base=chat_base,
        auth_base=auth_base,
        start_url=start_url,
        timeout=timeout,
        otp_timeout=otp_timeout,
        config=config,
        enroll_2fa=enroll_2fa,
        success=success,
        access_token=access_token,
        auth_body=auth_body,
        warning=warning,
    )
    probe, warning, at_probe_pending, final_gate_extra = _orch()._final_browser_at_gate(
        browser,
        access_token,
        auth_body,
        proxy=proxy,
        config=config,
        probe_fn=probe_fn,
        timeout=timeout,
        pre_refresh_at=pre_refresh_at,
        totp_secret=totp_secret,
        success=success,
        warning=warning,
        probe=probe,
        at_probe_pending=at_probe_pending,
    )
    machine.transition(RegistrationState.FINALIZE)
    result = _orch()._assemble_final_browser_result(
        page=page,
        driver_name=driver_name,
        email=email,
        password=password,
        password_used=password_used,
        full_name=full_name,
        birthdate=birthdate,
        device_id=device_id,
        account_key=account_key,
        browser_identity=browser_identity,
        browser_profile=browser_profile,
        browser_geo=browser_geo,
        browser_geo_enabled=browser_geo_enabled,
        geo_audit=geo_audit,
        proxy=proxy,
        proxy_metadata=proxy_metadata,
        config=config,
        mailbox=mailbox,
        success=success,
        error=error,
        warning=warning,
        probe=probe,
        at_probe_pending=at_probe_pending,
        access_token=access_token,
        auth_body=auth_body,
        session_info=session_info,
        cookie_header=cookie_header,
        twofa_result=twofa_result,
        totp_secret=totp_secret,
        final_gate_extra=final_gate_extra,
    )
    machine.transition(RegistrationState.COMPLETED)
    result["registration_machine"] = machine.snapshot()
    if run_started_mono is not None:
        result["timing"] = {
            "total_seconds": round(max(0.0, time.monotonic() - run_started_mono), 2),
            "source": "browser",
        }
    return result


def _browser_provider_failure_overrides(exc: BrowserRegistrationError) -> dict[str, Any]:
    """Classify provider account/quota vs rate-limit failures past the generic network default.

    Overrides ``failure_class`` via ``extra`` (which ``build_registration_result``
    merges before computing the retry decision), so policy/retry_guard derive
    consistent non-retryable ``configuration`` (no mailbox cooldown, row cleared)
    or ``rate_limit`` cooldown without editing the Rust ``_browser_failure_class`` port.
    """
    if exc.code != "browser302_session_create_failed":
        return {}
    detail = str(exc.detail or "").strip().upper()
    if "DYNAMIC_TRAFFIC_EXHAUSTED" in detail or any(
        marker in detail for marker in ("HTTP_400", "HTTP_401", "HTTP_402", "HTTP_403")
    ):
        return {"failure_class": "configuration"}
    if "HTTP_429" in detail or "RATE_LIMIT" in detail:
        return {"failure_class": "rate_limit"}
    return {}


def _handle_browser_registration_error(
    exc: BrowserRegistrationError,
    *,
    machine: RegistrationStateMachine,
    page: Any,
    driver_name: str,
    email: str,
    mailbox: Any,
    proxy_metadata: Mapping[str, Any] | None,
    geo_audit: dict[str, Any],
    diagnostics: dict[str, Any],
) -> dict[str, Any]:
    if machine.state is not RegistrationState.FAILED:
        machine.fail(exc.code)
    if page is not None:
        diagnostics = session._browser_diagnostics(page, driver_name)
    cancelled = exc.code == "registration_cancelled"
    logger.warning(
        "browser registration failed driver=%s code=%s cancelled=%s",
        driver_name,
        exc.code,
        cancelled,
    )
    return registration_result.build_registration_failure_result(
        error=dom_fields._safe_text(exc),
        failure_class="cancelled" if cancelled else session._browser_failure_class(exc.code),
        registration_state="cancelled" if cancelled else "failed",
        email=email,
        extra={
            "registration_driver": driver_name,
            "mailbox": registration_outcome._browser_mailbox_snapshot(mailbox),
            "registration_machine": machine.snapshot(),
            "browser_diagnostics": diagnostics,
            "proxy_audit": session._safe_proxy_audit(proxy_metadata),
            "fingerprint_geo_audit": geo_audit,
            "driver_capabilities": driver_capabilities(driver_name),
            **_orch()._browser_provider_failure_overrides(exc),
        },
    )


def _handle_unexpected_browser_crash(
    exc: Exception,
    *,
    machine: RegistrationStateMachine,
    page: Any,
    driver_name: str,
    email: str,
    mailbox: Any,
    proxy: str | None,
    proxy_metadata: Mapping[str, Any] | None,
    geo_audit: dict[str, Any],
    diagnostics: dict[str, Any],
) -> dict[str, Any]:
    if machine.state is not RegistrationState.FAILED:
        machine.fail(type(exc).__name__)
    if page is not None:
        diagnostics = session._browser_diagnostics(page, driver_name)
    error = redact_proxy_text(f"{type(exc).__name__}: {exc}", proxy)
    logger.error(
        "browser registration crashed driver=%s: %s",
        driver_name,
        error,
        exc_info=exc,
    )
    return registration_result.build_registration_failure_result(
        error=dom_fields._safe_text(error),
        failure_class=session._browser_failure_class(str(exc)),
        email=email,
        extra={
            "registration_driver": driver_name,
            "mailbox": registration_outcome._browser_mailbox_snapshot(mailbox),
            "registration_machine": machine.snapshot(),
            "browser_diagnostics": diagnostics,
            "proxy_audit": session._safe_proxy_audit(proxy_metadata),
            "fingerprint_geo_audit": geo_audit,
            "driver_capabilities": driver_capabilities(driver_name),
        },
    )
