"""Post-TOTP relogin, token refresh and the TOTP-challenge helpers.

Split out of :mod:`.orchestrator` (2026-12-31) so the browser driver's
relogin/token-refresh half (~800 lines) is addressable on its own instead of
living in the 2145-line entry module. ``orchestrator`` keeps a two-line
forwarder for every function here."""

from __future__ import annotations

from playwright.sync_api import Error as PlaywrightError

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
from . import decisions, dom_fields, flow_steps, form_steps, page_state, recovery, session

from ...registration import chatgpt_bootstrap
from ...registration import outcome as registration_outcome
from ...registration import progress as registration_progress
from ...mailbox import router as mailbox_pkg
from ...registration.state import RegistrationState, RegistrationStateMachine
from ..base import BrowserRegistrationError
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

_PRESERVED_TRUST_COOKIES = frozenset({"cf_clearance", "__cf_bm", "_cfuvid", "oai-did", "oai-sc", "_dd_s"})

_AUTH_FAILURE_ERRORS = (PlaywrightError, OSError, RuntimeError, TypeError, ValueError)


def _orch():
    """The orchestrator module, resolved at call time.

    The split moved bodies, not the patch surface: every orchestrator-level
    helper this module calls goes through here so ``patch.object(orchestrator,
    "<name>")`` still intercepts the call.
    """
    from . import orchestrator

    return orchestrator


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
    if settled_on_app and _orch()._relogin_has_live_session(browser, page, chat_base):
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
        outcome = _orch()._relogin_landing_tick(page, browser, want_totp=want_totp, chat_base=chat_base)
        if outcome:
            return outcome
        if page_state._email_verification_route(page):
            page_state._advance_email_verification(page)
        time.sleep(0.6)
    grace_deadline = time.monotonic() + max(0.0, float(grace_seconds))
    while time.monotonic() < grace_deadline:
        if _orch()._relogin_landing_tick(page, browser, want_totp=True, chat_base=chat_base) == "authenticated":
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
        outcome = _orch()._wait_for_relogin_landing(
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
            page, resent = _orch()._try_restart_or_resend_otp(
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
    if _orch()._acceptable_fresh_token(token, min_iat=min_iat, previous_access_token=previous_access_token):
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
        _orch()._goto_with_retry(page, chat_base, timeout_ms=max(5_000, min(30_000, int(timeout) * 1_000)))
    registration_progress.registration_stage("twofa_mint_session")
    # Require the JWT iat to be no earlier than landing confirmation (minus 15s
    # issuer clock-skew tolerance) so cookie-embedded intermediate ATs are skipped.
    session_info = _orch()._pull_fresh_post_totp_session(
        page,
        chat_base,
        email,
        min_iat=max(0.0, landing_ok_unix - 15),
        previous_access_token=previous_access_token,
        timeout_seconds=max(10, min(25, int(timeout))),
    )
    access_token = str((session_info or {}).get("access_token") or "").strip()
    if not access_token or access_token == previous_access_token:
        return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_stale_token")
    probe = session._browser_access_token_probe(
        browser,
        {"email": email, "access_token": access_token},
        timeout=max(10, min(30, int(timeout))),
        retries=0,
    )
    if int((probe or {}).get("status_code") or 0) != 200:
        return _orch()._relogin_failure(
            page,
            browser,
            driver_name,
            f"twofa_refresh_probe_failed_{(probe or {}).get('status_code') or 'unknown'}",
        )
    return {
        "ok": True,
        "access_token": access_token,
        "body": session_info.get("body") or {},
        "cookie_header": _orch()._safe_browser_cookie_header(browser),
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
        _ok, _err, final_warn, final_probe = _orch()._probe_browser_registration_token(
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
    preserved = _orch()._preserved_trust_cookies(ctx)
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
    me_status = _orch()._in_page_me_status(browser, access_token, timeout, chat_base=chat_base, device_id=device_id)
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
            return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_browser_page_missing")
        if mailbox_service is None:
            return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_mailbox_service_missing")
        registration_progress.registration_stage("twofa_relogin_nav")
        _orch()._clear_auth_session_cookies_preserving_trust(browser)
        add_cookie = getattr(browser, "add_device_cookie", None)
        if callable(add_cookie):
            add_cookie(device_id, chat_base, auth_base)
        page = getattr(browser, "page", None) or page
        # Mark the signup OTP (and any older mail) as seen before the login OTP
        # is requested; remail's 90s issuer grace would otherwise return the
        # stale signup code and the login verification would reject it.
        mailbox_pkg.snapshot_mailbox_message(mailbox, proxy=proxy)
        _orch()._goto_with_retry(page, start_url, timeout_ms=max(5_000, int(timeout) * 1_000))
        form_steps._maybe_accept_cookies(page)
        if page_state._manual_challenge(page) and not page_state._wait_for_challenge_clear(page, max_wait_seconds=30):
            return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_manual_challenge")
        # clear_cookies() + goto() can land on an unhydrated SPA shell; without
        # this readiness check _fill_email reports not_editable and falls back
        # to the pre-2FA AT invalidated by MFA activation (api-in-bom-108e0d).
        _orch()._ensure_signup_ready_with_reload(page, timeout=timeout, config=config)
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
                return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_manual_challenge")
            state = page_state._wait_for_registration_state(
                page, min(30, max(5, int(timeout))), browser=browser, config=config
            )
        if state == "identity_provider":
            return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_identity_provider")
        if state in {"password", "login_password"}:
            if dom_fields._click_passwordless_otp(page):
                state = page_state._wait_for_registration_state(page, 20, browser=browser, config=config)
            elif password:
                form_steps._fill_password_if_present(page, password, config=config)
                state = page_state._wait_for_registration_state(
                    page, min(30, max(5, int(timeout))), browser=browser, config=config
                )
            else:
                return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_passwordless_unavailable")
        if _orch()._is_totp_challenge(page):
            outcome = "totp"
        elif state in {"otp", "email"}:
            registration_progress.registration_stage("twofa_relogin_otp")
            page, code = _orch()._poll_post_totp_login_otp(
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
                return _orch()._relogin_failure(page, browser, driver_name, "twofa_refresh_otp_timeout")
            form_steps._fill_otp(page, str(code))
            outcome = _orch()._wait_for_relogin_landing(
                page,
                browser,
                timeout_seconds=min(30, max(5, int(timeout))),
                want_totp=True,
                config=config,
            )
        elif state == "authenticated":
            outcome = "authenticated"
        else:
            return _orch()._relogin_failure(page, browser, driver_name, f"twofa_refresh_login_state_{state}")
        if outcome == "totp":
            outcome = _orch()._submit_browser_totp_challenge(
                page, browser, totp_secret, max(20, min(45, int(timeout))), config
            )
        if outcome != "authenticated":
            return _orch()._relogin_failure(page, browser, driver_name, f"twofa_refresh_totp_phase_{outcome}")
        return _orch()._mint_fresh_post_totp_session_token(
            page,
            browser,
            chat_base=chat_base,
            email=email,
            driver_name=driver_name,
            timeout=timeout,
            previous_access_token=previous_access_token,
        )
    except BrowserRegistrationError as exc:
        return _orch()._relogin_failure(page, browser, driver_name, f"twofa_refresh_{exc.code}")
    except Exception as exc:
        return _orch()._relogin_failure(page, browser, driver_name, f"twofa_refresh_error_{type(exc).__name__}")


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
    refreshed = _orch()._refresh_post_totp_in_browser(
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
    return access_token, auth_body, _orch()._safe_browser_cookie_header(browser), merged_warning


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
    twofa_result, totp_secret = _orch()._enroll_browser_totp_and_warmup(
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
        and _orch()._pre_totp_token_still_active(
            browser, email, access_token, timeout, config, chat_base=chat_base, device_id=device_id
        )
    ):
        cookie_header = _orch()._safe_browser_cookie_header(browser)
    else:
        access_token, auth_body, cookie_header, warning = _orch()._apply_post_totp_token_refresh(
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
    probe_cfg = _orch()._pre_totp_probe_cfg(config, enroll_2fa)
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
