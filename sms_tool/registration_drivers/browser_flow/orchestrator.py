"""入口编排：run_browser_registration 把上面各层串成完整注册流程。依赖全部下层。"""

from __future__ import annotations

from playwright.sync_api import Error as PlaywrightError

import logging
import time
import uuid

logger = logging.getLogger(__name__)

# Cross-module calls go through the defining module's namespace (no
# from-import copies). A from-import binds the function object into THIS
# module's globals, so patching the source module would silently miss these
# call sites -- the exact "patch failure surface" the 2026-09-05 split had to
# patch around with tests/browser_flow_patch.py. Module attribute access makes
# the source module the only place a patch can land.
from . import decisions, dom_fields, flow_steps, form_steps, page_state, recovery, session
from .context import prepare_browser_context

from ...registration import chatgpt_bootstrap
from ...browser import fingerprint_pool as browser_fingerprint_pool
from ...registration import outcome as registration_outcome
from ...registration import progress as registration_progress
from ...registration import result as registration_result
from ...mailbox import router as mailbox_pkg
from ...proxy import entry as proxy_entry
from ...accounts import account_identity
from ...mailbox.service import MailboxService
from ...proxy.entry import redact_proxy_text
from ...registration.state import RegistrationState, RegistrationStateMachine
from ...utils import generate_password, random_birthdate, random_name
from .. import external_sessions
from ..base import DRIVERS, BrowserRegistrationError, driver_capabilities, normalize_registration_driver
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

_GOTO_FAIL_FAST_MARKERS = (
    "err_tunnel_connection_failed",
    "err_proxy_connection_failed",
    "connect tunnel failed",
    # Chromium's own connect timeout on the cloud container/proxy leg; an
    # in-place wait_until retry keeps the same dead exit (21:01 batch 0/4).
    "err_timed_out",
    "err_connection_timed_out",
)


def _goto_with_retry(page: Any, url: str, *, timeout_ms: int, attempts: int = 2) -> int:
    """Navigate with bounded recovery for transient proxy/edge failures.

    Camoucat can abort a ``domcontentloaded`` navigation after the document
    has already committed. A retry using ``commit`` lets the state classifier
    inspect that document instead of treating the abort as an account failure.
    """
    last_error: BaseException | None = None
    for attempt in range(1, max(1, int(attempts or 1)) + 1):
        try:
            wait_until = "domcontentloaded" if attempt == 1 else "commit"
            page.goto(url, wait_until=wait_until, timeout=timeout_ms)
            return attempt
        except Exception as exc:
            last_error = exc
            # Tunnel failure or Chromium's connect timeout means the proxy/cloud
            # leg did not answer: retrying the same exit with another wait_until
            # cannot succeed. Fail fast so the outer attempt can draw a fresh
            # session instead of burning another 30s.
            if any(m in str(exc).lower() for m in _GOTO_FAIL_FAST_MARKERS):
                raise
            if attempt >= attempts or not recovery.is_navigation_retryable(exc):
                raise
            registration_progress.registration_stage(
                "auth_flow_retry",
                detail=f"goto_retry={attempt};wait_until={wait_until};error={type(exc).__name__}",
            )
            try:
                page.wait_for_timeout(min(2_000, max(250, timeout_ms // 20)))
            except Exception:
                time.sleep(0.5)
    # The loop above either returns or raises, so this is unreachable; it exists
    # only to narrow ``last_error`` for the type checker.
    if last_error is None:  # pragma: no cover
        raise RuntimeError("goto retry loop exited without a navigation result")
    raise last_error


def _navigate_and_fill_signup_email(
    page: Any,
    browser: Any,
    *,
    machine: Any,
    email: str,
    mailbox: Any,
    proxy: str | None,
    device_id: str,
    start_url: str,
    chat_base: str,
    auth_base: str,
    timeout: int,
    config: Mapping[str, Any],
) -> int:
    """Open landing page, wait for email form and submit it; return issued-at anchor."""
    browser.add_device_cookie(device_id, chat_base, auth_base)
    machine.transition(RegistrationState.AUTH_FLOW)
    registration_progress.registration_stage("browser_navigate")
    _goto_with_retry(page, start_url, timeout_ms=timeout * 1_000)
    registration_progress.registration_stage("browser_signup_ready")
    form_steps._maybe_accept_cookies(page)
    chatgpt_bootstrap.run_anonymous_bootstrap(page, config)
    _ensure_signup_ready_with_reload(page, timeout=timeout, config=config)
    mailbox_pkg.snapshot_mailbox_message(mailbox, proxy=proxy)
    started = int(time.time())
    registration_progress.registration_stage("browser_email_fill")
    form_steps._fill_email(page, email, config=config)
    return started


def _run_in_browser_session(
    browser: Any,
    *,
    machine: Any,
    driver_name: str,
    email: str,
    mailbox: Any,
    mailbox_service: Any,
    password: str | None,
    full_name: str,
    birthdate: str,
    device_id: str,
    start_url: str,
    chat_base: str,
    auth_base: str,
    timeout: int,
    otp_timeout: int,
    config: Mapping[str, Any],
    proxy: str | None,
    proxy_metadata: Mapping[str, Any] | None,
    geo_audit: dict[str, Any],
    browser_identity: dict[str, Any],
    browser_profile: Mapping[str, Any],
    browser_geo: Mapping[str, Any] | None,
    browser_geo_enabled: bool,
    enroll_2fa: bool,
    probe_fn: Any,
    run_started_mono: float,
) -> dict[str, Any]:
    _country_check = decisions.proxy_country_check_mode(driver_name, config)
    if _country_check != "off":
        updated_metadata = _verify_browser_egress_country(
            browser,
            driver_name=driver_name,
            country_check=_country_check,
            timeout=timeout,
            proxy_metadata=proxy_metadata,
            geo_audit=geo_audit,
        )
        # Update in place so run_browser_registration's except-path finalize sees
        # the probe result too (tests and callers pass a shared dict).
        if isinstance(proxy_metadata, dict) and isinstance(updated_metadata, dict):
            proxy_metadata.clear()
            proxy_metadata.update(updated_metadata)
        else:
            proxy_metadata = updated_metadata
    page = browser.page
    started = _navigate_and_fill_signup_email(
        page,
        browser,
        machine=machine,
        email=email,
        mailbox=mailbox,
        proxy=proxy,
        device_id=device_id,
        start_url=start_url,
        chat_base=chat_base,
        auth_base=auth_base,
        timeout=timeout,
        config=config,
    )
    return _execute_post_email_browser_stages(
        page=page,
        browser=browser,
        machine=machine,
        mailbox_service=mailbox_service,
        mailbox=mailbox,
        driver_name=driver_name,
        start_url=start_url,
        email=email,
        password=password,
        full_name=full_name,
        birthdate=birthdate,
        device_id=device_id,
        account_key=email,
        browser_identity=browser_identity,
        browser_profile=browser_profile,
        browser_geo=browser_geo,
        browser_geo_enabled=browser_geo_enabled,
        geo_audit=geo_audit,
        chat_base=chat_base,
        auth_base=auth_base,
        timeout=timeout,
        otp_timeout=otp_timeout,
        started=started,
        proxy=proxy,
        proxy_metadata=proxy_metadata,
        config=config,
        enroll_2fa=enroll_2fa,
        probe_fn=probe_fn,
        run_started_mono=run_started_mono,
    )


def run_browser_registration(
    *,
    driver_name: str,
    proxy: str | None,
    password: str | None,
    mailbox: Any,
    config: Mapping[str, Any],
    browser_headless: bool | None = None,
    enroll_2fa: bool = True,
    probe_fn=None,
    session_factory=None,
    proxy_metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one browser registration; result matches the protocol result contract."""
    if session_factory is None:
        session_factory = external_sessions.create_browser_session
    pre = _validate_browser_registration_inputs(driver_name=driver_name, mailbox=mailbox, config=config)
    if isinstance(pre, dict):
        return pre
    driver_name, mailbox, email, mailbox_service = pre
    password = str(password or "").strip() or generate_password()
    full_name = " ".join(random_name())
    birthdate = random_birthdate()
    context = prepare_browser_context(config, driver_name, browser_headless)
    headless, timeout, otp_timeout = context.headless, context.timeout, context.otp_timeout
    machine = RegistrationStateMachine(registration_progress.registration_stage)
    machine.transition(RegistrationState.MAILBOX_READY)
    from ...storage import get_device_context

    device_context = get_device_context(email, runtime_config=config)
    device_id = str((device_context or {}).get("device_id") or uuid.uuid4())
    machine.transition(RegistrationState.IDENTITY_READY)
    chat_base, auth_base, start_url = context.chat_base, context.auth_base, context.start_url
    page = None
    diagnostics = {"driver": driver_name, "url_host": "", "title": ""}
    account_key = email
    browser_identity: dict[str, Any] = {
        "driver": driver_name,
        "profile_id": decisions.browser_profile_key(account_key, decisions.attempt_number(proxy_metadata)),
    }
    _browser_geo_enabled = bool(dom_fields._config_value(config, "browser_geo_alignment", True))
    _browser_geo, _browser_profile, locale, timezone_id, geo_audit, _browser_viewport = (
        _resolve_browser_geo_and_profile(
            driver_name=driver_name,
            proxy=proxy,
            proxy_metadata=proxy_metadata,
            device_id=device_id,
            locale=context.locale,
            timezone_id=context.timezone_id,
            browser_geo_enabled=_browser_geo_enabled,
            config=config,
        )
    )
    # Monotonic start anchor for the standardized browser ``timing`` block.
    run_started_mono = time.monotonic()
    try:
        # browser_slot bounds cold start; AUTH_FLOW switches to the auth gate.
        registration_progress.admit_registration_stage("browser_slot")
        registration_progress.registration_stage("browser_session_open")
        with flow_steps._browser_session_scope(
            driver_name=driver_name,
            config=config,
            proxy=proxy,
            headless=headless,
            timeout_ms=max(5_000, timeout * 1_000),
            locale=locale,
            timezone_id=timezone_id,
            browser_identity=browser_identity,
            viewport=_browser_viewport,
            session_factory=session_factory,
        ) as browser:
            return _run_in_browser_session(
                browser,
                machine=machine,
                driver_name=driver_name,
                email=email,
                mailbox=mailbox,
                mailbox_service=mailbox_service,
                password=password,
                full_name=full_name,
                birthdate=birthdate,
                device_id=device_id,
                start_url=start_url,
                chat_base=chat_base,
                auth_base=auth_base,
                timeout=timeout,
                otp_timeout=otp_timeout,
                config=config,
                proxy=proxy,
                proxy_metadata=proxy_metadata,
                geo_audit=geo_audit,
                browser_identity=browser_identity,
                browser_profile=_browser_profile,
                browser_geo=_browser_geo,
                browser_geo_enabled=_browser_geo_enabled,
                enroll_2fa=enroll_2fa,
                probe_fn=probe_fn,
                run_started_mono=run_started_mono,
            )
    except BrowserRegistrationError as exc:
        return _handle_browser_registration_error(
            exc,
            machine=machine,
            page=page,
            driver_name=driver_name,
            email=email,
            mailbox=mailbox,
            proxy_metadata=proxy_metadata,
            geo_audit=geo_audit,
            diagnostics=diagnostics,
        )
    except Exception as exc:
        return _handle_unexpected_browser_crash(
            exc,
            machine=machine,
            page=page,
            driver_name=driver_name,
            email=email,
            mailbox=mailbox,
            proxy=proxy,
            proxy_metadata=proxy_metadata,
            geo_audit=geo_audit,
            diagnostics=diagnostics,
        )


def _execute_post_email_browser_stages(
    *,
    page: Any,
    browser: Any,
    machine: RegistrationStateMachine,
    mailbox_service: Any,
    mailbox: Any,
    driver_name: str,
    start_url: str,
    email: str,
    password: str | None,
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
    timeout: int,
    otp_timeout: int,
    started: int,
    proxy: str | None,
    proxy_metadata: Mapping[str, Any] | None,
    config: Mapping[str, Any],
    enroll_2fa: bool,
    probe_fn: Any,
    run_started_mono: float | None = None,
) -> dict[str, Any]:
    password_used = _advance_to_otp_or_post_password_state(
        page,
        browser=browser,
        machine=machine,
        password=password,
        timeout=timeout,
        config=config,
    )
    page = _poll_and_submit_browser_otp(
        page,
        browser=browser,
        machine=machine,
        mailbox_service=mailbox_service,
        mailbox=mailbox,
        driver_name=driver_name,
        start_url=start_url,
        email=email,
        password=password,
        timeout=timeout,
        otp_timeout=otp_timeout,
        started=started,
        proxy=proxy,
        config=config,
    )
    page = _complete_post_otp_profile_and_navigate(
        page,
        browser=browser,
        machine=machine,
        full_name=full_name,
        birthdate=birthdate,
        chat_base=chat_base,
        timeout=timeout,
        config=config,
    )
    return _finalize_browser_registration(
        page=page,
        browser=browser,
        machine=machine,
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
        chat_base=chat_base,
        auth_base=auth_base,
        start_url=start_url,
        timeout=timeout,
        otp_timeout=otp_timeout,
        proxy=proxy,
        proxy_metadata=proxy_metadata,
        config=config,
        enroll_2fa=enroll_2fa,
        probe_fn=probe_fn,
        mailbox=mailbox,
        mailbox_service=mailbox_service,
        run_started_mono=run_started_mono,
    )


def _validate_browser_registration_inputs(
    *,
    driver_name: str,
    mailbox: Any,
    config: Mapping[str, Any],
) -> tuple[str, Any, str, Any] | dict[str, Any]:
    try:
        driver_name = normalize_registration_driver(driver_name)
    except ValueError as exc:
        return registration_result.build_registration_failure_result(
            error=dom_fields._safe_text(str(exc)),
            failure_class="configuration",
            extra={"registration_driver": str(driver_name or "")},
        )
    if driver_name == "protocol":
        return registration_result.build_registration_failure_result(
            error="unsupported_registration_driver:protocol",
            failure_class="configuration",
            extra={"registration_driver": driver_name},
        )
    try:
        mailbox = mailbox_pkg.ensure_mailbox_account(mailbox)
    except Exception:
        return registration_result.build_registration_failure_result(
            error="browser_mailbox_setup_failed",
            failure_class="mailbox",
            extra={
                "registration_driver": driver_name,
                "mailbox": registration_outcome._browser_mailbox_snapshot(mailbox),
            },
        )
    email = str(getattr(mailbox, "email", "") or "").strip()
    if not email:
        return registration_result.build_registration_failure_result(
            error="mailbox_required",
            extra={"registration_driver": driver_name},
        )
    try:
        mailbox_service = MailboxService.create(config)
    except Exception:
        return registration_result.build_registration_failure_result(
            error="browser_mailbox_service_unavailable",
            failure_class="network",
            email=email,
            extra={
                "registration_driver": driver_name,
                "mailbox": registration_outcome._browser_mailbox_snapshot(mailbox),
            },
        )
    return driver_name, mailbox, email, mailbox_service


def _resolve_browser_geo_and_profile(
    *,
    driver_name: str,
    proxy: str | None,
    proxy_metadata: Mapping[str, Any] | None,
    device_id: str,
    locale: str,
    timezone_id: str,
    browser_geo_enabled: bool,
    config: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], str, str, dict[str, str], Any]:
    browser_geo = browser_fingerprint_pool.detect_proxy_exit_geo(proxy, enabled=browser_geo_enabled)
    browser_profile = browser_fingerprint_pool.select_browser_profile(browser_geo, seed=device_id, config=config)
    locale, timezone_id = decisions.aligned_locale_timezone(browser_profile, locale, timezone_id)
    locale_parts = str(locale or "").replace("_", "-").split("-")
    locale_country = locale_parts[-1] if len(locale_parts) > 1 else ""
    spec = DRIVERS.get(driver_name)
    locale_managed = driver_name in decisions.SCREEN_MANAGED_DRIVERS or bool(spec is not None and spec.remote_browser)
    geo_audit = {
        "fingerprint_country": (locale_country if locale_managed else ""),
        "exit_country": str((browser_geo or {}).get("country") or (proxy_metadata or {}).get("actual_country") or ""),
        "source": ("geo_probe" if (browser_geo or {}).get("country") else "preflight"),
    }
    viewport = decisions.browser_screen_size(browser_profile, driver_name)
    return browser_geo, browser_profile, locale, timezone_id, geo_audit, viewport


def _verify_browser_egress_country(
    browser: Any,
    *,
    driver_name: str,
    country_check: str,
    timeout: int,
    proxy_metadata: Mapping[str, Any] | None,
    geo_audit: dict[str, Any],
) -> Mapping[str, Any] | None:
    # Non-blocking audit: pre-browser geo probe already measured exit_country;
    # do not spend another ~6s browser navigation re-measuring the same exit.
    known_exit = str(geo_audit.get("exit_country") or "").strip()
    if country_check != "blocking" and known_exit:
        if proxy_metadata is not None and not str(proxy_metadata.get("actual_country") or "").strip():
            proxy_metadata = {**proxy_metadata, "actual_country": known_exit}
        return proxy_metadata
    verification = external_sessions.verify_browser_proxy_country(
        browser,
        expected_country=str((proxy_metadata or {}).get("expected_country") or ""),
        timeout_seconds=min(20, timeout),
    )
    actual_measured = str(verification.get("actual_country") or "").strip()
    if proxy_metadata is not None:
        updated = dict(proxy_metadata)
        updated["actual_country"] = actual_measured or str(updated.get("actual_country") or "")
        proxy_metadata = updated
    if actual_measured:
        geo_audit["exit_country"] = actual_measured
        geo_audit["source"] = "browser_probe"
    if not verification.get("ok"):
        country_error = str(verification.get("error") or "unknown")
        if country_check == "blocking":
            raise BrowserRegistrationError(f"{driver_name}_proxy_country_mismatch", country_error)
        country_detail = str(country_error)
        expected_c = str((proxy_metadata or {}).get("expected_country") or "")
        actual_c = str(verification.get("actual_country") or "")
        if expected_c or actual_c:
            country_detail += f" (expected={expected_c} actual={actual_c})"
        logger.warning("egress country probe (%s, non-fatal): %s", driver_name, country_detail)
    return proxy_metadata


def _ensure_signup_ready_with_reload(page: Any, *, timeout: int, config: Mapping[str, Any]) -> None:
    # Early reload beats waiting out the full page timeout on a stalled SPA
    # shell (measured 47.9s + 51.6s retry = ~100s lost before reload kicked in).
    # Operator override registration.stage_timeouts.auth_flow still wins.
    try:
        page_state._ensure_signup_page_ready(
            page,
            timeout_seconds=recovery.stage_timeout(config, "auth_flow", min(22, timeout), maximum=120),
            config=config,
        )
    except BrowserRegistrationError as exc:
        if exc.code != "browser_email_field_missing":
            raise
        registration_progress.registration_stage("auth_flow_retry", detail="signup_ready_reload")
        try:
            page.reload(wait_until="commit", timeout=max(5_000, min(20_000, timeout * 1_000)))
        except Exception:
            pass
        page_state._ensure_signup_page_ready(
            page,
            timeout_seconds=recovery.stage_timeout(config, "auth_flow", min(25, timeout), maximum=120),
            config=config,
        )


def _wait_and_validate_user_register_state(
    page: Any,
    *,
    browser: Any,
    timeout: int,
    config: Mapping[str, Any],
) -> str:
    state = page_state._wait_for_registration_state(
        page,
        recovery.stage_timeout(config, "user_register", min(timeout, 30), maximum=120),
        browser=browser,
        config=config,
    )
    if state == "challenge":
        if not page_state._wait_for_challenge_clear(page, max_wait_seconds=30):
            raise BrowserRegistrationError("manual_challenge_required")
        state = page_state._wait_for_registration_state(
            page,
            recovery.stage_timeout(config, "user_register", min(timeout, 30), maximum=120),
            browser=browser,
            config=config,
        )
        if state == "challenge":
            raise BrowserRegistrationError("manual_challenge_required")
    if state == "identity_provider":
        raise BrowserRegistrationError("browser_unexpected_identity_provider")
    if state == "login_password":
        raise BrowserRegistrationError("browser_existing_account")
    if state == "unknown":
        raise BrowserRegistrationError("browser_registration_state_unknown")
    return state


def _wait_for_post_password_state(
    page: Any,
    *,
    browser: Any,
    timeout: int,
    config: Mapping[str, Any],
) -> str:
    """Wait until the password SPA routes away from the password form.

    The form stays mounted for a moment after submit, so a single state probe
    answers "password" and the caller then skips the OTP poll entirely (the
    password is accepted server-side, the code is never typed).
    """
    deadline = time.monotonic() + max(5, min(int(timeout or 15), 30))
    state = "password"
    while time.monotonic() < deadline:
        page = getattr(browser, "page", None) or page
        state = _wait_and_validate_user_register_state(page, browser=browser, timeout=timeout, config=config)
        if state != "password":
            return state
        try:
            page.wait_for_timeout(600)
        except (PlaywrightError, RuntimeError, OSError, ValueError, TypeError):
            time.sleep(0.6)
    return state


def _advance_to_otp_or_post_password_state(
    page: Any,
    *,
    browser: Any,
    machine: RegistrationStateMachine,
    password: str | None,
    timeout: int,
    config: Mapping[str, Any],
) -> bool:
    machine.transition(RegistrationState.USER_REGISTER)
    prefer_password = form_steps._prefer_password_signup_mode(config)
    state = _wait_and_validate_user_register_state(page, browser=browser, timeout=timeout, config=config)
    if prefer_password and state == "otp":
        if form_steps._try_enter_signup_password_page(
            page, timeout_ms=min(20_000, max(5_000, int(timeout or 15) * 1_000))
        ):
            page = getattr(browser, "page", None) or page
            state = _wait_and_validate_user_register_state(page, browser=browser, timeout=timeout, config=config)
    if state == "password":
        password_used = form_steps._fill_password_if_present(page, password or "", config=config)
    else:
        password_used = False
    if prefer_password and not password_used:
        cur_path = urlsplit(str(getattr(page, "url", "") or "")).path or "/"
        raise BrowserRegistrationError("browser_password_step_unavailable", f"state={state} path={cur_path}")
    machine.transition(RegistrationState.EMAIL_OTP_SEND)
    if password_used:
        _wait_for_post_password_state(page, browser=browser, timeout=timeout, config=config)
    return password_used


def _try_restart_or_resend_otp(
    browser: Any,
    page: Any,
    *,
    start_url: str,
    email: str,
    password: str | None,
    timeout: int,
    config: Mapping[str, Any],
) -> tuple[Any, bool]:
    restarted = False
    if not dom_fields._page_is_alive(page):
        try:
            page, _ = flow_steps._restart_email_otp_flow(
                browser,
                page,
                start_url=start_url,
                email=email,
                password=password or "",
                timeout_seconds=timeout,
                config=config,
            )
            restarted = True
        except Exception:
            restarted = False
    if restarted:
        return page, True
    # OpenAI's /email-verification resend control is a form submit with a
    # localized label and no intent/resend attribute; plain selectors miss it.
    return page, (bool(dom_fields._click_resend(page)) or _click_verification_resend(page))


def _click_verification_resend(page: Any) -> bool:
    """Click the localized /email-verification resend control via one DOM evaluate."""
    try:
        return (
            page.evaluate(
                """() => {
              const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
                && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
              const controls = [...document.querySelectorAll('button,input[type=submit],a,[role=button]')].filter(visible);
              const target = controls.find(el => {
                const text = String(el.textContent || el.value || '').toLowerCase();
                return /resend|send again|重新发送|重新发送验证码|再发一次/.test(text);
              });
              if (target) { target.click(); return true; }
              const form = document.querySelector('form[action*="resend"],form[action*="email-verification"]');
              const submit = form && [...form.querySelectorAll('button,input[type=submit]')].find(visible);
              if (submit) { submit.click(); return true; }
              return false;
            }"""
            )
            is True
        )
    except PlaywrightError:
        return False


def _poll_and_submit_browser_otp(
    page: Any,
    *,
    browser: Any,
    machine: RegistrationStateMachine,
    mailbox_service: Any,
    mailbox: Any,
    driver_name: str,
    start_url: str,
    email: str,
    password: str | None,
    timeout: int,
    otp_timeout: int,
    started: int,
    proxy: str | None,
    config: Mapping[str, Any],
) -> Any:
    if dom_fields._otp_fields(page) is None:
        return page
    machine.transition(RegistrationState.EMAIL_OTP_WAIT)
    excluded_otps: set[str] = set()
    for otp_attempt in range(3):
        otp = flow_steps._poll_browser_otp(
            mailbox_service,
            mailbox,
            browser=browser,
            page=page,
            driver_name=driver_name,
            subject_keyword="verification code|login code",
            timeout=otp_timeout,
            issued_after_unix=started,
            proxy=proxy,
            excluded_otps=excluded_otps,
        )
        if not otp and otp_attempt > 0:
            otp = mailbox_service.poll_otp(
                mailbox,
                subject_keyword="verification code|login code",
                timeout=min(15, otp_timeout),
                issued_after_unix=0,
                proxy=proxy,
                excluded_otps=set(),
            )
        if not otp:
            if otp_attempt < 2:
                page, resent = _try_restart_or_resend_otp(
                    browser,
                    page,
                    start_url=start_url,
                    email=email,
                    password=password,
                    timeout=timeout,
                    config=config,
                )
                if resent:
                    started = int(time.time())
                    continue
            raise BrowserRegistrationError("browser_email_otp_timeout")
        page = getattr(browser, "page", None) or page
        excluded_otps.add(str(otp))
        machine.transition(RegistrationState.EMAIL_OTP_VALIDATE)
        form_steps._fill_otp(page, str(otp))
        outcome = page_state._wait_after_otp_submit(
            page,
            timeout_seconds=recovery.stage_timeout(config, "email_otp_validate", min(30, timeout), maximum=120),
            require_transition=True,
        )
        if outcome in {"accepted", "pending"}:
            return page
        if outcome == "invalid" and otp_attempt < 2:
            page, resent = _try_restart_or_resend_otp(
                browser,
                page,
                start_url=start_url,
                email=email,
                password=password,
                timeout=timeout,
                config=config,
            )
            if resent:
                started = int(time.time())
    raise BrowserRegistrationError("browser_email_otp_rejected")


def _complete_post_otp_profile_and_navigate(
    page: Any,
    *,
    browser: Any,
    machine: RegistrationStateMachine,
    full_name: str,
    birthdate: str,
    chat_base: str,
    timeout: int,
    config: Mapping[str, Any],
) -> Any:
    state = page_state._post_otp_registration_state(
        page,
        browser=browser,
        timeout_seconds=recovery.stage_timeout(config, "create_account", min(30, max(5, timeout)), maximum=180),
        config=config,
    )
    for retry_round in range(2):
        if state not in {"unknown", "email_verification_stuck"}:
            break
        registration_progress.registration_stage(
            "create_account_retry",
            detail=("email_verification_reload" if state == "email_verification_stuck" else "state_probe_retry")
            + (f"_round{retry_round + 1}" if retry_round else ""),
        )
        if state == "email_verification_stuck":
            try:
                page.reload(wait_until="commit", timeout=max(5_000, timeout * 1_000))
            except Exception:
                pass
        page = getattr(browser, "page", None) or page
        # Each reload gets the same bounded 30s probe budget as the first check;
        # two 45s rounds made a genuinely stuck route burn ~140s before failing.
        state = page_state._post_otp_registration_state(
            page,
            browser=browser,
            timeout_seconds=recovery.stage_timeout(config, "create_account", min(30, max(10, timeout)), maximum=180),
            config=config,
        )
    page = getattr(browser, "page", None) or page
    machine.transition(RegistrationState.CREATE_ACCOUNT)
    if page_state._profile_completion_required(state):
        form_steps._complete_profile(page, full_name, birthdate)
        profile_done = page_state._wait_for_profile_completion(
            page,
            timeout_seconds=recovery.stage_timeout(config, "create_account", min(30, max(5, timeout)), maximum=120),
            config=config,
        )
        if not profile_done:
            registration_progress.registration_stage("create_account_retry", detail="profile_completion_retry")
            profile_done = page_state._wait_for_profile_completion(
                page,
                timeout_seconds=recovery.stage_timeout(config, "create_account", min(20, max(5, timeout)), maximum=120),
                config=config,
            )
        if not profile_done:
            raise BrowserRegistrationError("browser_profile_submit_timeout")
    if page_state._manual_challenge(page):
        if not page_state._wait_for_challenge_clear(page, max_wait_seconds=30):
            raise BrowserRegistrationError("manual_challenge_required")
    if hasattr(browser, "ensure_chatgpt_context"):
        page = dom_fields._prepare_session_page(browser, page, timeout)
    elif decisions.needs_chat_base_navigation(chat_base, str(page.url or "")):
        _goto_with_retry(page, chat_base, timeout_ms=timeout * 1_000)
    form_steps._maybe_dismiss_chatgpt_onboarding(page, config=config)
    return page


def _enroll_browser_totp_and_warmup(
    page: Any,
    *,
    access_token: str,
    device_id: str,
    chat_base: str,
    success: bool,
    enroll_2fa: bool,
    config: Mapping[str, Any],
) -> tuple[dict[str, Any], str]:
    twofa_result: dict[str, Any] = {"ok": False, "reason": "disabled"}
    totp_secret = ""
    if success and enroll_2fa:
        try:
            twofa_result = session._bind_totp_in_browser(page, access_token, device_id, chat_base=chat_base)
            if twofa_result.get("ok"):
                totp_secret = str(twofa_result.get("totp_secret") or "")
            elif not twofa_result.get("error"):
                twofa_result = {"ok": False, "reason": "browser_driver_deferred"}
        except (BrowserRegistrationError, AttributeError, OSError, RuntimeError, TypeError, ValueError) as exc:
            twofa_result = {"ok": False, "reason": f"browser_totp_exception: {type(exc).__name__}"}
    elif enroll_2fa:
        twofa_result = {"ok": False, "reason": "registration_not_successful"}
    return twofa_result, totp_secret


def _browser_registration_country(
    proxy: str | None,
    geo_audit: Mapping[str, Any],
    browser_geo: Mapping[str, Any] | None,
    identity_context: Mapping[str, Any],
) -> str:
    measured = str(geo_audit.get("exit_country") or "") or str((browser_geo or {}).get("country") or "")
    affinity_raw = identity_context.get("proxy_affinity")
    affinity = affinity_raw.get("country") if isinstance(affinity_raw, Mapping) else ""
    aff_country = str(identity_context.get("geo_country") or affinity or "")
    return proxy_entry.resolve_registration_country(
        proxy,
        measured_country=measured,
        affinity_country=aff_country,
    )


def _pinned_fingerprint_key(browser_identity: Mapping[str, Any]) -> str:
    driver = str(browser_identity.get("driver") or "").strip().lower()
    return "chrome152" if driver == "browser302" else ""


def _build_browser_identity_context(
    *,
    proxy: str | None,
    proxy_metadata: Mapping[str, Any] | None,
    device_id: str,
    account_key: str,
    browser_identity: Mapping[str, Any],
    browser_profile: Mapping[str, Any],
    browser_geo: Mapping[str, Any] | None,
    browser_geo_enabled: bool,
    config: Mapping[str, Any],
) -> tuple[dict[str, Any], str]:
    raw_index = (proxy_metadata or {}).get("pool_index")
    identity_context: dict[str, Any] = dict(
        account_identity.create_registration_identity(
            proxy,
            pool_index=-1 if raw_index in (None, "") else int(raw_index),
            fingerprint_key=_pinned_fingerprint_key(browser_identity),
            device_id=str(device_id),
            account_key=account_key,
            browser_identity=browser_identity,
            config=config,
        )
    )
    identity_context["browser_fingerprint_profile"] = str(browser_profile.get("browser_fingerprint_profile") or "")
    identity_context["browser_profile_index"] = int(browser_profile.get("browser_profile_index", 0))
    identity_context["fingerprint_seed"] = str(browser_profile.get("fingerprint_seed") or device_id)
    identity_context["geo_country"] = str((browser_geo or {}).get("country") or "")
    identity_context["geo_timezone"] = str((browser_geo or {}).get("timezone") or "")
    identity_context["geo_ip"] = str((browser_geo or {}).get("ip") or "")
    geo_cc = decisions.geo_affinity_country(browser_geo, browser_geo_enabled)
    if geo_cc:
        affinity = dict(identity_context.get("proxy_affinity") or {})
        affinity["country"] = geo_cc
        identity_context["proxy_affinity"] = affinity
    auth_fingerprint_profile = str(
        identity_context.get("browser_fingerprint_profile") or identity_context.get("fingerprint_key") or ""
    )
    return identity_context, auth_fingerprint_profile


def _safe_browser_cookie_header(browser: Any) -> str:
    """Read fallback cookies without letting a dead context crash finalize."""
    try:
        return str(browser.cookie_header() or "")
    except (PlaywrightError, OSError, RuntimeError):
        return ""


def _pre_totp_probe_cfg(config: Mapping[str, Any], enroll_2fa: bool) -> Mapping[str, Any]:
    """When post-2FA relogin will mint a fresh verified AT, do not multi-probe the AT that 2FA revokes."""
    if not enroll_2fa:
        return config
    reg_raw = config.get("registration")
    reg = dict(reg_raw) if isinstance(reg_raw, Mapping) else {}
    reg["at_stability_probe_count"] = 1
    reg["at_stability_probe_delay_seconds"] = 0
    return {**config, "registration": reg}


def _is_totp_challenge(page: Any) -> bool:
    """True when the auth page is asking for the authenticator code (not email OTP)."""
    result = page.evaluate(
        """() => {
          const href = String(location.href || '');
          const path = String(location.pathname || '').toLowerCase();
          const body = String(document.body?.innerText || '').toLowerCase().slice(0, 4000);
          if (/mfa[-_]?challenge|\\/mfa\\b|\\/totp\\b|two[-_]?factor|authenticator|\\/2fa\\b/.test(path + ' ' + href.toLowerCase())) {
            return true;
          }
          return /authenticator|authentication app|two-factor authentication|two factor authentication|验证器|身份验证器|双重验证|两步验证/.test(body);
        }"""
    )
    return bool(result)


_RELOGIN_LANDING_JS = r"""() => {
  const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
    && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
  const href = String(location.href || '');
  const path = String(location.pathname || '').toLowerCase();
  const host = String(location.hostname || '').toLowerCase();
  const inputs = [...document.querySelectorAll('input')].filter(visible);
  const attrs = el => [el.type, el.name, el.id, el.autocomplete, el.inputMode,
    el.getAttribute('aria-label'), el.getAttribute('placeholder')].filter(Boolean).join(' ').toLowerCase();
  const numeric = inputs.filter(el => /numeric|tel|number/.test(attrs(el)));
  const otp = inputs.some(el => {
    const value = attrs(el);
    return value.includes('one-time-code') || /(^|\s)(otp|code|verification_code|email_otp)(\s|$)/.test(value)
      || (/numeric|tel/.test(value) && /otp|code|verification/.test(value));
  }) || (numeric.length >= 4 && numeric.length <= 8);
  const body = String(document.body?.innerText || '').toLowerCase().slice(0, 4000);
  const challenge = /verify you are human|captcha|security challenge|unusual activity|checking your browser|just a moment|performing security verification|验证您是真人|安全验证|人机验证/.test(body)
    || !!document.querySelector('iframe[src*="challenge"],iframe[src*="captcha"],iframe[src*="turnstile"],iframe[src*="challenges.cloudflare.com"],[class*="cf-chl"],[id*="turnstile"]');
  const totpHref = /mfa[-_]?challenge|\/mfa\b|\/totp\b|two[-_]?factor|authenticator|\/2fa\b/.test(path + ' ' + href.toLowerCase());
  const totpText = /authenticator|authentication app|two-factor authentication|two factor authentication|验证器|身份验证器|双重验证|两步验证/.test(body);
  const authOtpVisible = otp && (host === 'auth.openai.com' || /\/(email-verification|otp|mfa|challenge|log-in|login)/.test(path));
  const invalid = authOtpVisible && (inputs.some(el => String(el.getAttribute('aria-invalid') || '').toLowerCase() === 'true')
    || [...document.querySelectorAll('[role="alert"]')].some(el => (el.innerText || el.textContent || '').trim()));
  return {url: href, host, path, otp, totp: totpHref || totpText, challenge, invalid};
}"""


def _relogin_has_live_session(browser: Any, page: Any, chat_base: str) -> bool:
    """Confirm an authenticated ChatGPT session via cookie or one in-page session fetch."""
    errors = (PlaywrightError, OSError, RuntimeError, TypeError, ValueError)
    context = getattr(browser, "context", None)
    cookies_fn = getattr(context, "cookies", None) if context is not None else None
    if callable(cookies_fn):
        try:
            cookies = cookies_fn()
            if isinstance(cookies, list):
                for item in cookies:
                    if isinstance(item, Mapping) and str(item.get("name") or "") in (
                        "__Secure-next-auth.session-token",
                        "next-auth.session-token",
                    ):
                        return True
        except errors:
            logger.debug("relogin session cookie lookup failed")
    try:
        raw = session._fetch_session_in_page(page, f"{chat_base.rstrip('/')}/api/auth/session", 4000)
        body = raw.get("body") if isinstance(raw, Mapping) else None
        if isinstance(body, Mapping) and body.get("accessToken"):
            return True
    except errors:
        logger.debug("relogin in-page session proof fetch failed")
    return False


def _relogin_landing_tick(page: Any, browser: Any, *, want_totp: bool, chat_base: str) -> str:
    """One single-evaluate landing classification; returns '' when still pending."""
    try:
        raw = page.evaluate(_RELOGIN_LANDING_JS)
    except (PlaywrightError, OSError, RuntimeError, TypeError, ValueError):
        return ""
    snap = raw if isinstance(raw, Mapping) else {}
    url = str(snap.get("url") or "")
    host = str(snap.get("host") or "").lower()
    path = str(snap.get("path") or "").lower()
    if url and not host:
        host = url.split("//", 1)[-1].split("/", 1)[0].lower()
        rest = url.split("//", 1)[-1]
        path = ("/" + rest.split("/", 1)[1].split("?", 1)[0]).lower() if "/" in rest else "/"
    chat_host = host == "chatgpt.com" or host.endswith(".chatgpt.com")
    on_chat_web = chat_host and not (path == "/auth" or path.startswith("/auth/"))
    settled_on_app = on_chat_web and not snap.get("challenge") and not snap.get("otp")
    # On the ChatGPT app with session proof, login already succeeded -- never
    # let residual OTP/TOTP text heuristics mask it.
    if settled_on_app and _relogin_has_live_session(browser, page, chat_base):
        return "authenticated"
    if snap.get("challenge"):
        return "challenge"
    if want_totp and snap.get("totp"):
        return "totp"
    if snap.get("invalid") and snap.get("otp"):
        return "invalid"
    return ""


def _wait_for_relogin_landing(
    page: Any,
    browser: Any,
    *,
    timeout_seconds: int,
    want_totp: bool,
    config: Mapping[str, Any],
    grace_seconds: float = 15.0,
) -> str:
    """Wait after an OTP submit for TOTP challenge, authenticated, or rejection.

    Uses one merged DOM probe per tick (one CDP round trip instead of five), and
    after timeout grants a bounded grace window for the final OAuth redirect to
    ``chatgpt.com`` to settle (eliminating boundary races that misread landed
    sessions as ``unknown``).
    """
    chat_base = str(
        dom_fields._config_value(config, "chat_base", form_steps.endpoints.CHATGPT_BASE)
        or form_steps.endpoints.CHATGPT_BASE
    )
    deadline = time.monotonic() + max(1, int(timeout_seconds or 20))
    while time.monotonic() < deadline:
        outcome = _relogin_landing_tick(page, browser, want_totp=want_totp, chat_base=chat_base)
        if outcome:
            return outcome
        if page_state._email_verification_route(page):
            page_state._advance_email_verification(page)
        time.sleep(0.6)
    grace_deadline = time.monotonic() + max(0.0, float(grace_seconds))
    while time.monotonic() < grace_deadline:
        if _relogin_landing_tick(page, browser, want_totp=True, chat_base=chat_base) == "authenticated":
            return "authenticated"
        time.sleep(0.8)
    return "unknown"


def _submit_browser_totp_challenge(
    page: Any,
    browser: Any,
    totp_secret: str,
    timeout_seconds: int,
    config: Mapping[str, Any],
) -> str:
    for attempt in range(2):
        try:
            code = session._totp_now(totp_secret)
        except (ImportError, AttributeError, TypeError, ValueError) as exc:
            return f"totp_code_failed:{type(exc).__name__}"
        form_steps._fill_otp(page, code)
        outcome = _wait_for_relogin_landing(
            page,
            browser,
            timeout_seconds=min(20, max(5, int(timeout_seconds))),
            want_totp=False,
            config=config,
        )
        if outcome != "invalid" or attempt:
            return outcome
        # A stale 30s TOTP window needs the next code; retry once after rollover.
        wait_ms = int(min(30.0, max(0.5, 30.5 - (time.time() % 30.0))) * 1000)
        try:
            page.wait_for_timeout(wait_ms)
        except (AttributeError, OSError, RuntimeError, TypeError):
            time.sleep(wait_ms / 1000.0)
    return "invalid"


def _relogin_failure(page: Any, browser: Any, driver_name: str, error: str) -> dict[str, Any]:
    diagnostics = session._browser_diagnostics(page, driver_name) if page is not None else {}
    return {"ok": False, "error": error, "browser_diagnostics": diagnostics}


def _poll_post_totp_login_otp(
    page: Any,
    *,
    browser: Any,
    mailbox_service: Any,
    mailbox: Any,
    driver_name: str,
    start_url: str,
    email: str,
    password: str,
    timeout: int,
    otp_timeout: int,
    otp_issued_after: int,
    proxy: str | None,
    config: Mapping[str, Any],
) -> tuple[Any, str | None]:
    """Post-2FA login OTP polling with the main flow's resend + skew-tolerant fallback.

    Replaces the old single blind 120s poll (one missed/delayed mail cost a full
    two minutes and failed token refresh). Each round is bounded, tracks
    ``excluded_otps``, resends between rounds, and runs a relaxed window retry
    to absorb local-vs-mailbox clock skew without accepting signup codes.
    """
    excluded_otps: set[str] = set()
    issued_after = max(0, int(otp_issued_after or 0))
    first_budget = max(25, min(int(otp_timeout or 90), 50))
    for otp_attempt in range(3):
        code = flow_steps._poll_browser_otp(
            mailbox_service,
            mailbox,
            browser=browser,
            page=page,
            driver_name=driver_name,
            subject_keyword="verification code|login code",
            timeout=first_budget if otp_attempt == 0 else max(20, first_budget // 2),
            issued_after_unix=issued_after,
            proxy=proxy,
            excluded_otps=excluded_otps,
        )
        if not code and otp_attempt > 0:
            code = flow_steps._poll_browser_otp(
                mailbox_service,
                mailbox,
                browser=browser,
                page=page,
                driver_name=driver_name,
                subject_keyword="verification code|login code",
                timeout=15,
                issued_after_unix=max(0, issued_after - 30),
                proxy=proxy,
                excluded_otps=excluded_otps,
            )
        if code:
            return page, str(code)
        if otp_attempt < 2:
            registration_progress.registration_stage("twofa_relogin_otp", detail="resend")
            page, resent = _try_restart_or_resend_otp(
                browser,
                page,
                start_url=start_url,
                email=email,
                password=password,
                timeout=timeout,
                config=config,
            )
            if resent:
                # ReMail's /v1/pickup can lag the provider timestamp or the
                # local clock; drop the strict cutoff after a resend so a real
                # login code isn't discarded by a few seconds of skew.
                issued_after = max(0, int(time.time()) - 30)
    return page, None


def _acceptable_fresh_token(token: str, *, min_iat: float, previous_access_token: str) -> bool:
    if not token or token == previous_access_token:
        return False
    iat = session.jwt_iat(token)
    return iat == 0 or iat >= min_iat


def _pull_fresh_post_totp_session(
    page: Any,
    chat_base: str,
    email: str,
    *,
    min_iat: float,
    previous_access_token: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Pull a fresh post-landing AT; if stale/missing, reload chatgpt.com to rotate session once."""
    budget = max(5, int(timeout_seconds))
    try:
        info = session._session_payload_in_page(
            page, chat_base, email, timeout_seconds=budget, min_token_iat=max(0.0, min_iat)
        )
    except BrowserRegistrationError:
        info = {}
    token = str((info or {}).get("access_token") or "").strip()
    if _acceptable_fresh_token(token, min_iat=min_iat, previous_access_token=previous_access_token):
        return info
    # Already on chatgpt.com (relogin landed) but NextAuth returned the cached
    # intermediate AT: reload once to force a session refresh and pull again.
    reload_fn = getattr(page, "reload", None)
    if callable(reload_fn):
        try:
            reload_fn(wait_until="domcontentloaded", timeout=15_000)
        except (PlaywrightError, OSError, RuntimeError, TypeError, ValueError):
            logger.debug("post-2FA session rotation reload failed")
    try:
        info2 = session._session_payload_in_page(page, chat_base, email, timeout_seconds=15)
    except BrowserRegistrationError:
        return {}
    token2 = str((info2 or {}).get("access_token") or "").strip()
    return info2 if token2 and token2 != previous_access_token else {}


def _mint_fresh_post_totp_session_token(
    page: Any,
    browser: Any,
    *,
    chat_base: str,
    email: str,
    driver_name: str,
    timeout: int,
    previous_access_token: str,
) -> dict[str, Any]:
    landing_ok_unix = time.time()
    ensure = getattr(browser, "ensure_chatgpt_context", None)
    if callable(ensure):
        ensure(auto_jump_wait=3)
    page = getattr(browser, "page", None) or page
    if decisions.needs_chat_base_navigation(chat_base, str(getattr(page, "url", "") or "")):
        _goto_with_retry(page, chat_base, timeout_ms=max(5_000, min(30_000, int(timeout) * 1_000)))
    registration_progress.registration_stage("twofa_mint_session")
    # Require the JWT iat to be no earlier than landing confirmation (minus 15s
    # issuer clock-skew tolerance) so cookie-embedded intermediate ATs are skipped.
    session_info = _pull_fresh_post_totp_session(
        page,
        chat_base,
        email,
        min_iat=max(0.0, landing_ok_unix - 15),
        previous_access_token=previous_access_token,
        timeout_seconds=max(10, min(25, int(timeout))),
    )
    access_token = str((session_info or {}).get("access_token") or "").strip()
    if not access_token or access_token == previous_access_token:
        return _relogin_failure(page, browser, driver_name, "twofa_refresh_stale_token")
    probe = session._browser_access_token_probe(
        browser,
        {"email": email, "access_token": access_token},
        timeout=max(10, min(30, int(timeout))),
        retries=0,
    )
    if int((probe or {}).get("status_code") or 0) != 200:
        return _relogin_failure(
            page,
            browser,
            driver_name,
            f"twofa_refresh_probe_failed_{(probe or {}).get('status_code') or 'unknown'}",
        )
    return {
        "ok": True,
        "access_token": access_token,
        "body": session_info.get("body") or {},
        "cookie_header": _safe_browser_cookie_header(browser),
    }


def _final_browser_at_gate(
    browser: Any,
    access_token: str,
    auth_body: Any,
    *,
    proxy: str | None,
    config: Mapping[str, Any],
    probe_fn: Any,
    timeout: int,
    pre_refresh_at: str,
    totp_secret: str,
    success: bool,
    warning: str,
    probe: dict[str, Any],
    at_probe_pending: bool,
) -> tuple[dict[str, Any], str, bool, dict[str, Any]]:
    """Probe the final post-2FA/fallback AT; never save a 401-revoked AT as healthy."""
    final_probe = probe
    pending = at_probe_pending
    overrides: dict[str, Any] = {}
    if (totp_secret or access_token != pre_refresh_at) and str(access_token or "").strip():
        _ok, _err, final_warn, final_probe = _probe_browser_registration_token(
            browser,
            access_token,
            auth_body,
            proxy=proxy,
            config=config,
            enroll_2fa=True,  # single probe, zero stability delay on the final token
            probe_fn=probe_fn,
            timeout=timeout,
        )
        pending = recovery.probe_pending(access_token, final_probe, _ok)
        status_code = int((final_probe or {}).get("status_code") or 0)
        if status_code == 401:
            # The account itself is created (and cookies/TOTP are saved), but this
            # AT is already revoked server-side. Mark status='at_invalid' (WPF:
            # AT失效) with a fresh 401 probe so account recovery can re-login for
            # a new AT instead of treating the dead pre-2FA AT as AT-200 ready.
            if "at_invalid_relogin_required" not in warning:
                warning = f"{warning};at_invalid_relogin_required" if warning else "at_invalid_relogin_required"
            logger.warning("final browser AT probe returned 401; marked at_invalid for relogin")
            overrides = {
                "status": "at_invalid",
                "post_registration_ready": False,
                "registration_success_basis": "at_token_revoked",
                "registration_warning": warning,
                "at_probe": final_probe,
            }
        elif status_code == 0:
            # Transport failure at the final gate: warn instead of declaring
            # the saved pre-2FA AT healthy (ab4/ab5/ab6 dropped unnoticed).
            if "at_probe_transport_unknown" not in warning:
                warning = f"{warning};at_probe_transport_unknown" if warning else "at_probe_transport_unknown"
        elif status_code != 200:
            if "at_probe_unexpected_status" not in warning:
                warning = (
                    f"{warning};at_probe_unexpected_status:{status_code}"
                    if warning
                    else f"at_probe_unexpected_status:{status_code}"
                )
    return final_probe, warning, pending, overrides


_PRESERVED_TRUST_COOKIES = frozenset({"cf_clearance", "__cf_bm", "_cfuvid", "oai-did", "oai-sc", "_dd_s"})
_AUTH_FAILURE_ERRORS = (PlaywrightError, OSError, RuntimeError, TypeError, ValueError)


def _preserved_trust_cookies(ctx: Any) -> list[dict[str, Any]]:
    cookies_fn = getattr(ctx, "cookies", None)
    if not callable(cookies_fn):
        return []
    try:
        raw_list = cookies_fn()
    except _AUTH_FAILURE_ERRORS:
        return []
    if not isinstance(raw_list, list):
        return []
    return [
        dict(item)
        for item in raw_list
        if isinstance(item, Mapping)
        and str(item.get("name") or "") in _PRESERVED_TRUST_COOKIES
        and item.get("domain")
        and item.get("value")
    ]


def _clear_auth_session_cookies_preserving_trust(browser: Any) -> None:
    """Drop NextAuth/Auth0 login cookies without nuking Cloudflare/device trust cookies."""
    ctx = getattr(browser, "context", None)
    clear_cookies = getattr(ctx, "clear_cookies", None)
    if not callable(clear_cookies):
        return
    preserved = _preserved_trust_cookies(ctx)
    clear_cookies()
    add_cookies = getattr(ctx, "add_cookies", None)
    if preserved and callable(add_cookies):
        try:
            add_cookies(preserved)
        except _AUTH_FAILURE_ERRORS:
            logger.debug("post-2FA trust cookie restore failed")


def _in_page_me_status(browser: Any, access_token: str, timeout: int, *, chat_base: str, device_id: str) -> int:
    """Probe GET /backend-api/me in-page (authentic ChatGPT Web call); 0 on transport failure."""
    fetch_fn = getattr(browser, "fetch_json", None)
    if not callable(fetch_fn) or not str(access_token or "").strip():
        return 0
    try:
        hdrs = {"Authorization": f"Bearer {access_token}"}
        if device_id:
            hdrs["oai-device-id"] = str(device_id)
        me_res = fetch_fn(
            f"{str(chat_base or form_steps.endpoints.CHATGPT_BASE).rstrip('/')}/backend-api/me",
            timeout_ms=max(8_000, min(20_000, int(timeout or 20) * 1_000)),
            headers=hdrs,
        )
        return int(me_res.get("status") or me_res.get("status_code") or 0) if isinstance(me_res, Mapping) else 0
    except _AUTH_FAILURE_ERRORS:
        return 0


def _pre_totp_token_still_active(
    browser: Any,
    email: str,
    access_token: str,
    timeout: int,
    config: Mapping[str, Any],
    *,
    chat_base: str = form_steps.endpoints.CHATGPT_BASE,
    device_id: str = "",
) -> bool:
    """Match Protocol Lane (_enroll_and_activate_inline): keep AT #1 when inline MFA leaves it active.

    Checks ``GET /backend-api/me`` inside the browser page first, then falls back to
    ``_browser_access_token_probe``. Set registration.browser_post_2fa_relogin to force.
    """
    policy = (
        str(dom_fields._config_value(config, "browser_post_2fa_relogin", "if_revoked") or "if_revoked").strip().lower()
    )
    if policy == "always":
        return False
    if policy in {"never", "off", "false", "0"}:
        return bool(str(access_token or "").strip())
    me_status = _in_page_me_status(browser, access_token, timeout, chat_base=chat_base, device_id=device_id)
    if me_status == 200:
        return True
    if me_status in {401, 403}:
        return False
    try:
        probe = session._browser_access_token_probe(
            browser,
            {"email": email, "access_token": access_token},
            timeout=max(10, min(20, int(timeout or 20))),
            retries=0,
        )
        return int((probe or {}).get("status_code") or 0) == 200
    except _AUTH_FAILURE_ERRORS:
        return False


def _refresh_post_totp_in_browser(
    *,
    browser: Any,
    page: Any,
    email: str,
    mailbox: Any,
    mailbox_service: Any,
    totp_secret: str,
    previous_access_token: str,
    device_id: str,
    password: str,
    proxy: str | None,
    driver_name: str,
    chat_base: str,
    auth_base: str,
    start_url: str,
    timeout: int,
    otp_timeout: int,
    config: Mapping[str, Any],
) -> dict[str, Any]:
    """Re-login inside the connected browser and mint a fresh post-2FA AT."""
    try:
        if page is None or not callable(getattr(page, "goto", None)):
            return _relogin_failure(page, browser, driver_name, "twofa_refresh_browser_page_missing")
        if mailbox_service is None:
            return _relogin_failure(page, browser, driver_name, "twofa_refresh_mailbox_service_missing")
        registration_progress.registration_stage("twofa_relogin_nav")
        _clear_auth_session_cookies_preserving_trust(browser)
        add_cookie = getattr(browser, "add_device_cookie", None)
        if callable(add_cookie):
            add_cookie(device_id, chat_base, auth_base)
        page = getattr(browser, "page", None) or page
        # Mark the signup OTP (and any older mail) as seen before the login OTP
        # is requested; remail's 90s issuer grace would otherwise return the
        # stale signup code and the login verification would reject it.
        mailbox_pkg.snapshot_mailbox_message(mailbox, proxy=proxy)
        _goto_with_retry(page, start_url, timeout_ms=max(5_000, int(timeout) * 1_000))
        form_steps._maybe_accept_cookies(page)
        if page_state._manual_challenge(page) and not page_state._wait_for_challenge_clear(page, max_wait_seconds=30):
            return _relogin_failure(page, browser, driver_name, "twofa_refresh_manual_challenge")
        # clear_cookies() + goto() can land on an unhydrated SPA shell; without
        # this readiness check _fill_email reports not_editable and falls back
        # to the pre-2FA AT invalidated by MFA activation (api-in-bom-108e0d).
        _ensure_signup_ready_with_reload(page, timeout=timeout, config=config)
        registration_progress.registration_stage("twofa_relogin_email_fill")
        form_steps._fill_email(page, email, config=config)
        # OTP can only be issued after the email is submitted; recording this
        # before navigation+fill biased the window ~20-30s early against mail
        # timestamps when the local clock is ahead of the mailbox provider.
        otp_issued_after = max(0, int(time.time()) - 10)
        registration_progress.registration_stage("twofa_relogin_email_wait")
        state = page_state._wait_for_registration_state(
            page, min(30, max(5, int(timeout))), browser=browser, config=config
        )
        if state == "challenge":
            if not page_state._wait_for_challenge_clear(page, max_wait_seconds=30):
                return _relogin_failure(page, browser, driver_name, "twofa_refresh_manual_challenge")
            state = page_state._wait_for_registration_state(
                page, min(30, max(5, int(timeout))), browser=browser, config=config
            )
        if state == "identity_provider":
            return _relogin_failure(page, browser, driver_name, "twofa_refresh_identity_provider")
        if state in {"password", "login_password"}:
            if dom_fields._click_passwordless_otp(page):
                state = page_state._wait_for_registration_state(page, 20, browser=browser, config=config)
            elif password:
                form_steps._fill_password_if_present(page, password, config=config)
                state = page_state._wait_for_registration_state(
                    page, min(30, max(5, int(timeout))), browser=browser, config=config
                )
            else:
                return _relogin_failure(page, browser, driver_name, "twofa_refresh_passwordless_unavailable")
        if _is_totp_challenge(page):
            outcome = "totp"
        elif state in {"otp", "email"}:
            registration_progress.registration_stage("twofa_relogin_otp")
            page, code = _poll_post_totp_login_otp(
                page,
                browser=browser,
                mailbox_service=mailbox_service,
                mailbox=mailbox,
                driver_name=driver_name,
                start_url=start_url,
                email=email,
                password=password,
                timeout=timeout,
                otp_timeout=otp_timeout,
                otp_issued_after=otp_issued_after,
                proxy=proxy,
                config=config,
            )
            if not code:
                return _relogin_failure(page, browser, driver_name, "twofa_refresh_otp_timeout")
            form_steps._fill_otp(page, str(code))
            outcome = _wait_for_relogin_landing(
                page,
                browser,
                timeout_seconds=min(30, max(5, int(timeout))),
                want_totp=True,
                config=config,
            )
        elif state == "authenticated":
            outcome = "authenticated"
        else:
            return _relogin_failure(page, browser, driver_name, f"twofa_refresh_login_state_{state}")
        if outcome == "totp":
            outcome = _submit_browser_totp_challenge(page, browser, totp_secret, max(20, min(45, int(timeout))), config)
        if outcome != "authenticated":
            return _relogin_failure(page, browser, driver_name, f"twofa_refresh_totp_phase_{outcome}")
        return _mint_fresh_post_totp_session_token(
            page,
            browser,
            chat_base=chat_base,
            email=email,
            driver_name=driver_name,
            timeout=timeout,
            previous_access_token=previous_access_token,
        )
    except BrowserRegistrationError as exc:
        return _relogin_failure(page, browser, driver_name, f"twofa_refresh_{exc.code}")
    except Exception as exc:
        return _relogin_failure(page, browser, driver_name, f"twofa_refresh_error_{type(exc).__name__}")


def _apply_post_totp_token_refresh(
    *,
    browser: Any,
    success: bool,
    totp_secret: str,
    access_token: str,
    auth_body: Any,
    warning: str,
    email: str,
    mailbox: Any,
    password: str | None,
    password_used: bool,
    device_id: str,
    proxy: str | None,
    chat_base: str,
    config: Mapping[str, Any],
    timeout: int,
    page: Any = None,
    mailbox_service: Any = None,
    driver_name: str = "",
    auth_base: str = "",
    start_url: str = "",
    otp_timeout: int = 90,
) -> tuple[str, Any, str, str]:
    """Mint and verify a post-2FA AT inside the browser; never fatal."""
    if not (success and totp_secret):
        return access_token, auth_body, browser.cookie_header(), warning
    refreshed = _refresh_post_totp_in_browser(
        browser=browser,
        page=page if page is not None else getattr(browser, "page", None),
        email=email,
        mailbox=mailbox,
        mailbox_service=mailbox_service,
        totp_secret=totp_secret,
        previous_access_token=access_token,
        device_id=device_id,
        password=(password or "") if password_used else "",
        proxy=proxy,
        driver_name=driver_name,
        chat_base=chat_base,
        auth_base=auth_base,
        start_url=start_url or f"{chat_base.rstrip('/')}/auth/login",
        timeout=timeout,
        otp_timeout=otp_timeout,
        config=config,
    )
    if refreshed.get("ok"):
        return (
            str(refreshed["access_token"]),
            refreshed["body"],
            str(refreshed["cookie_header"]),
            warning,
        )
    logger.warning(
        "post-2FA browser relogin failed: %s page=%s",
        str(refreshed.get("error") or "unknown")[:120],
        str(refreshed.get("browser_diagnostics") or {})[:300],
    )
    merged_warning = f"{warning};twofa_post_token_refresh_failed" if warning else "twofa_post_token_refresh_failed"
    # Function-local import: observability is outside frozen module edges for
    # registration_drivers; emit reaches both stdout (WPF panel) and file log.
    from ...observability.operator_output import emit as _emit_operator

    _emit_operator(
        logger,
        "  [!] Post-2FA token refresh failed (%s); kept pre-2FA AT",
        str(refreshed.get("error") or "unknown")[:80],
    )
    return access_token, auth_body, _safe_browser_cookie_header(browser), merged_warning


def _enroll_and_refresh_post_totp(
    *,
    page: Any,
    browser: Any,
    machine: RegistrationStateMachine,
    driver_name: str,
    email: str,
    mailbox: Any,
    mailbox_service: Any,
    password: str | None,
    password_used: bool,
    device_id: str,
    proxy: str | None,
    chat_base: str,
    auth_base: str,
    start_url: str,
    timeout: int,
    otp_timeout: int,
    config: Mapping[str, Any],
    enroll_2fa: bool,
    success: bool,
    access_token: str,
    auth_body: Any,
    warning: str,
) -> tuple[str, Any, str, str, dict[str, Any], str]:
    # Inline MFA enrollment does NOT revoke the signup AT; only force the cold
    # relogin when AT #1 is no longer 200 active.
    if success and not enroll_2fa:
        session._post_registration_dwell(config)
    machine.transition(RegistrationState.TOTP_ENROLL)
    if success and enroll_2fa:
        registration_progress.registration_stage("totp_bind_api")
    twofa_result, totp_secret = _enroll_browser_totp_and_warmup(
        page,
        access_token=access_token,
        device_id=device_id,
        chat_base=chat_base,
        success=success,
        enroll_2fa=enroll_2fa,
        config=config,
    )
    # Inline MFA enrollment does NOT revoke the signup AT (same as Protocol Lane's
    # _enroll_and_activate_inline). Probe AT #1 first and skip the cold 2nd OAuth grant
    # when AT #1 is still 200 active, avoiding OpenAI's concurrent-grant anti-ATO sweep.
    if (
        success
        and totp_secret
        and _pre_totp_token_still_active(
            browser, email, access_token, timeout, config, chat_base=chat_base, device_id=device_id
        )
    ):
        cookie_header = _safe_browser_cookie_header(browser)
    else:
        access_token, auth_body, cookie_header, warning = _apply_post_totp_token_refresh(
            browser=browser,
            page=page,
            success=success,
            totp_secret=totp_secret,
            access_token=access_token,
            auth_body=auth_body,
            warning=warning,
            email=email,
            mailbox=mailbox,
            mailbox_service=mailbox_service,
            password=password,
            password_used=password_used,
            device_id=device_id,
            proxy=proxy,
            driver_name=driver_name,
            chat_base=chat_base,
            auth_base=auth_base,
            start_url=start_url,
            config=config,
            timeout=timeout,
            otp_timeout=otp_timeout,
        )
    if success:
        page = getattr(browser, "page", None) or page
        chatgpt_bootstrap.run_authenticated_bootstrap(page, access_token, device_id=device_id, config=config)
        if enroll_2fa:
            session._post_registration_dwell(config)
    return access_token, auth_body, cookie_header, warning, twofa_result, totp_secret


def _probe_browser_registration_token(
    browser: Any,
    access_token: str,
    auth_body: Any,
    *,
    proxy: str | None,
    config: Mapping[str, Any],
    enroll_2fa: bool,
    probe_fn: Any,
    timeout: int,
) -> tuple[bool, str, str, dict[str, Any]]:
    # Local import: avoids an outward layer-4 -> layer-3 module edge.
    from ...registration.cancel import cancellable_sleep

    effective_probe_fn = probe_fn
    if effective_probe_fn is None:
        effective_probe_fn = lambda account, **kwargs: session._browser_access_token_probe(
            browser,
            account,
            timeout=int(kwargs.get("timeout") or timeout),
            retries=0,  # outer stability-probe policy owns retries (no 2x3 nesting)
        )
    probe_cfg = _pre_totp_probe_cfg(config, enroll_2fa)
    raw_reg = config.get("registration") if isinstance(config, Mapping) else None
    reg_section = dict(raw_reg) if isinstance(raw_reg, Mapping) else {}
    if "at_probe_timeout_seconds" not in reg_section:
        # Browser in-page fetch has higher per-request overhead; fail faster.
        reg_section["at_probe_timeout_seconds"] = 15
        probe_cfg = {**probe_cfg, "registration": reg_section}
    probe = registration_outcome._probe_registration_access_token(
        access_token,
        auth_body,
        proxy=(None if effective_probe_fn is not None else proxy),
        cfg=probe_cfg,
        probe_fn=effective_probe_fn,
        stage_fn=registration_progress.registration_stage,
        sleep_fn=cancellable_sleep,
    )
    success, error, warning = registration_outcome._registration_outcome(True, {}, access_token, probe)
    return success, str(error), str(warning), probe if isinstance(probe, dict) else {}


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
    identity_context, auth_fingerprint_profile = _build_browser_identity_context(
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
        registration_country=_browser_registration_country(proxy, geo_audit, browser_geo, identity_context),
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
    success, error, warning, probe = _probe_browser_registration_token(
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
    access_token, auth_body, cookie_header, warning, twofa_result, totp_secret = _enroll_and_refresh_post_totp(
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
    probe, warning, at_probe_pending, final_gate_extra = _final_browser_at_gate(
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
    result = _assemble_final_browser_result(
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
            **_browser_provider_failure_overrides(exc),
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


def run_playwright_registration(**kwargs: Any) -> dict[str, Any]:
    return run_browser_registration(driver_name="playwright", **kwargs)


def build_browser_session_file(result: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a browser result through the same canonical session builder."""
    from ...session.builder import build_session_file

    return build_session_file(dict(result or {}))
