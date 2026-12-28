"""会话与账号产物提取（access token 探测、session payload、诊断、TOTP 绑定）。依赖 dom_fields。"""

from __future__ import annotations

import base64
import json
import logging
import os
import random
import time

from . import dom_fields

from ...accounts.account_liveness import CODEX_USAGE_URL, account_chatgpt_id, quota_result_from_payload
from ...kernel.native_loader import load_native_module
from ..base import BrowserRegistrationError
from ..browser_session import PlaywrightBrowserSession
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import urlsplit


logger = logging.getLogger(__name__)


def jwt_iat(token: Any) -> float:
    """Return the ``iat`` claim of a JWT access token, or 0.0 when undecodable."""
    parts = str(token or "").split(".")
    if len(parts) != 3:
        return 0.0
    try:
        raw = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        return float(payload.get("iat") or 0.0) if isinstance(payload, dict) else 0.0
    except (ValueError, TypeError, KeyError, UnicodeDecodeError):
        return 0.0


_NATIVE_BROWSER_FLOW_SESSION = load_native_module(
    "sms-registration-rs",
    "sms_registration_rs.browser_flow_session",
    "RUST_ANYTHING_UNIT_BROWSER_FLOW_SESSION",
)
_NATIVE_BROWSER_FAILURE_CLASS = getattr(_NATIVE_BROWSER_FLOW_SESSION, "_browser_failure_class", None)


def _browser_access_token_probe(
    browser: Any, account: Mapping[str, Any], *, timeout: int = 30, retries: int = 1
) -> dict[str, Any]:
    """Probe usage through the connected browser's own network exit.

    Cloud browser providers can terminate traffic in a different country than
    the worker process.  The browser-context request keeps registration and
    the post-registration AT check on the same egress.
    """
    token = str(account.get("access_token") or "").strip()
    if not token:
        return quota_result_from_payload(
            {"status_code": 0, "body": {"error": "missing_access_token"}},
            status_code=0,
            mode="browser",
            transport_ok=False,
        )
    if os.environ.get("CAMOUCAT_PROBE_TRACE"):
        try:
            page_url = str(getattr(getattr(browser, "page", None), "url", "") or "")
        except Exception:
            page_url = "<unknown>"
        logger.warning(
            "[AT_PROBE_TRACE] driver=%s page_url=%s target=%s",
            type(getattr(browser, "driver", browser)).__name__,
            page_url,
            CODEX_USAGE_URL,
        )
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    device_id = str(account.get("device_id") or "").strip()
    if device_id:
        headers["oai-device-id"] = device_id
    account_id = account_chatgpt_id(account)
    if account_id:
        headers["Chatgpt-Account-Id"] = account_id
    last_exc: Exception | None = None
    for attempt in range(max(0, int(retries)) + 1):
        if attempt:
            # A transport exception (navigation race, transiently closed
            # context) is recoverable; an HTTP answer is not, so only
            # exceptions reach this retry.
            logger.warning(
                "browser access-token probe transport failed, retrying once: %s",
                _probe_error_text(last_exc, token),
            )
            time.sleep(2.0)
        try:
            try:
                payload = browser.fetch_json(
                    CODEX_USAGE_URL,
                    timeout_ms=max(5_000, int(timeout or 30) * 1_000),
                    headers=headers,
                )
            except TypeError as exc:
                # Compatibility for small third-party browser adapters that have
                # not adopted the optional headers parameter yet.
                if "headers" not in str(exc):
                    raise
                payload = browser.fetch_json(
                    CODEX_USAGE_URL,
                    timeout_ms=max(5_000, int(timeout or 30) * 1_000),
                )
            status_code = (
                int(payload.get("status") or payload.get("status_code") or 0) if isinstance(payload, Mapping) else 0
            )
            if os.environ.get("CAMOUCAT_PROBE_TRACE"):
                logger.warning(
                    "[AT_PROBE_TRACE] raw payload status=%s body=%s",
                    status_code,
                    str(payload.get("body"))[:300] if isinstance(payload, Mapping) else payload,
                )
            result = quota_result_from_payload(
                payload,
                status_code=status_code,
                mode="browser",
                account_id=account_id,
                transport_ok=200 <= status_code < 300,
            )
            error = str(result.get("error") or "")
            if token and token in error:
                error = error.replace(token, "[REDACTED]")
            result["error"] = dom_fields._safe_text(error)
            return result
        except Exception as exc:
            last_exc = exc
    return {
        "ok": False,
        "mode": "browser",
        "status": "unknown",
        "quota_status": "检测失败",
        "status_code": 0,
        # Playwright failures arrive as a bare ``Error`` type name; the real
        # cause (timeout, closed context, navigation interrupted) only exists
        # in the message, so record it instead of the class name.
        "error": _probe_error_text(last_exc, token),
        **({"account_id": account_id} if account_id else {}),
    }


def _probe_error_text(exc: Exception | None, token: str) -> str:
    message = dom_fields._safe_text(str(exc or "")).strip()
    if not message:
        message = type(exc).__name__ if exc is not None else "unknown"
    if token and token in message:
        message = message.replace(token, "[REDACTED]")
    return message[:300]


def _fetch_session_endpoint(session, session_url: str, timeout_ms: int):
    """GET the session endpoint, tolerating adapters with fewer keyword arguments."""
    try:
        return session.fetch_json(session_url, timeout_ms=timeout_ms, context_timeout_ms=timeout_ms)
    except TypeError as exc:
        if "context_timeout_ms" in str(exc):
            try:
                return session.fetch_json(session_url, timeout_ms=timeout_ms)
            except TypeError as inner:
                if "timeout_ms" not in str(inner):
                    raise
                return session.fetch_json(session_url)
        if "timeout_ms" not in str(exc):
            raise
        return session.fetch_json(session_url)


_IN_PAGE_SESSION_JS = """async ({url, timeoutMs}) => {
                  const controller = new AbortController();
                  const timer = setTimeout(() => controller.abort(), Math.max(1, timeoutMs));
                  try {
                    const response = await fetch(url, {
                      credentials: "include", cache: "no-store",
                      headers: {accept: "application/json"}, signal: controller.signal,
                    });
                    const text = await response.text();
                    let body;
                    try { body = JSON.parse(text); } catch (_) { body = {raw: text.slice(0, 500)}; }
                    return {status: response.status, body};
                  } catch (error) {
                    return {status: 0, body: {}, error: String((error && error.name) || error || "fetch_failed")};
                  } finally { clearTimeout(timer); }
                }"""


def _fetch_session_in_page(page: Any, session_url: str, timeout_ms: int) -> dict[str, Any]:
    raw = page.evaluate(_IN_PAGE_SESSION_JS, {"url": session_url, "timeoutMs": timeout_ms})
    return raw if isinstance(raw, dict) else {"status": 0, "body": {}}


def _select_live_page(session) -> None:
    """Let a driver that owns its own page selection recover before the next poll."""
    select_page = getattr(session, "select_live_page", None)
    if not callable(select_page):
        return
    try:
        select_page()
    except Exception as exc:
        logger.debug("browser flow session diagnostic ignored: %s", exc)


def _session_token_candidate(body: dict[str, Any], email: str) -> tuple[str, str, dict[str, Any]]:
    """Return ``(access_token, id_token, user)``; raise on a foreign-account session."""
    _session_raw: object = body.get("session")
    candidate = _session_raw if isinstance(_session_raw, dict) else body
    access_token = str(
        candidate.get("accessToken") or candidate.get("access_token") or body.get("accessToken") or ""
    ).strip()
    _user_raw: object = candidate.get("user")
    user = _user_raw if isinstance(_user_raw, dict) else body.get("user")
    if not access_token:
        return "", "", user or {}
    user_email = str((user or {}).get("email") or "").strip().lower()
    if user_email and user_email != email.lower():
        raise BrowserRegistrationError("browser_session_email_mismatch")
    id_token = str(candidate.get("idToken") or candidate.get("id_token") or "")
    return access_token, id_token, user or {}


def _session_failure_code(last_error_marker: str, last_status: int, last_fetch_error: str) -> str:
    """Map the last poll outcome onto the stable failure code callers branch on."""
    if "chatgpt_context_unavailable" in last_error_marker:
        return "browser_chatgpt_context_unavailable"
    if last_status == 429:
        return "browser_session_rate_limited"
    if last_status >= 500:
        return "browser_session_unavailable"
    if last_status and last_status != 200:
        return "browser_session_http_error"
    if last_fetch_error and not last_status:
        return "browser_session_request_failed"
    return "browser_session_access_token_missing"


def _session_failure_details(
    session,
    *,
    last_status: int,
    last_body_keys: list[str],
    attempts: int,
    last_fetch_error: str,
) -> str:
    """Operator-facing detail string for a failed session read."""
    details = f"http_{last_status or 'unknown'}"
    if last_body_keys:
        details += ":keys=" + ",".join(last_body_keys)
    details += f":attempts={attempts}"
    if last_fetch_error:
        details += ":error=" + last_fetch_error
    state_fn = getattr(session, "context_state", None)
    if not callable(state_fn):
        return details
    try:
        state: Any = state_fn()
        if isinstance(state, dict):
            details += ":host=" + str(state.get("current_host") or "")
            details += ":session_cookie=" + ("present" if state.get("session_cookie_present") else "absent")
    except Exception as exc:
        logger.debug("browser flow session diagnostic ignored: %s", exc)
    return details


def _poll_session(
    fetch_fn: Callable[[str, int], Any],
    *,
    chat_base: str,
    email: str,
    timeout_seconds: int,
    default_timeout: int,
    failure_session: Any = None,
    on_fetch_error: Callable[[], None] | None = None,
    min_token_iat: float = 0.0,
) -> dict[str, Any]:
    """Shared ``/api/auth/session`` polling loop for session-adapter and in-page fetch."""
    deadline = time.monotonic() + max(1, int(timeout_seconds or default_timeout))
    session_url = f"{chat_base.rstrip('/')}/api/auth/session"
    last_status = 0
    last_body_keys: list[str] = []
    last_fetch_error = ""
    last_error_marker = ""
    consecutive_closed = 0
    attempts = 0
    while time.monotonic() < deadline:
        attempts += 1
        remaining_ms = max(1_000, min(5_000, int(max(0.1, deadline - time.monotonic()) * 1_000)))
        try:
            raw = fetch_fn(session_url, remaining_ms)
            payload = raw if isinstance(raw, dict) else {}
            last_fetch_error = str(payload.get("error") or "")
        except BrowserRegistrationError:
            raise
        except Exception as exc:
            last_fetch_error = type(exc).__name__
            if dom_fields._session_context_closed(f"{type(exc).__name__}: {exc}"):
                consecutive_closed += 1
                if consecutive_closed >= 2:
                    raise BrowserRegistrationError("browser_session_context_closed", last_fetch_error) from exc
            else:
                consecutive_closed = 0
            if on_fetch_error is not None:
                on_fetch_error()
            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(1, remaining))
            continue
        last_status = int(payload.get("status") or 0)
        body = payload.get("body")
        if not isinstance(body, dict):
            body = {}
        last_body_keys = sorted(str(key) for key in body.keys())[:30]
        error_marker = dom_fields._session_error_marker(body)
        last_error_marker = error_marker
        if dom_fields._session_context_closed(error_marker):
            consecutive_closed += 1
            if consecutive_closed >= 2:
                raise BrowserRegistrationError("browser_session_context_closed", f"http_{last_status or 'unknown'}")
        else:
            consecutive_closed = 0
        terminal_error = dom_fields._terminal_session_error(last_status, error_marker)
        if terminal_error:
            raise BrowserRegistrationError(terminal_error, f"http_{last_status or 'unknown'}")
        access_token, id_token, user = _session_token_candidate(body, email)
        if access_token and min_token_iat > 0:
            issued_at = jwt_iat(access_token)
            # Reject cached intermediate-session ATs minted before landing settled.
            # Opaque non-JWT tokens (iat == 0) are left to the caller's own checks.
            if issued_at > 0 and issued_at < min_token_iat:
                access_token = ""
        if access_token:
            return {
                "body": body,
                "access_token": access_token,
                "id_token": id_token,
                "user": user,
                "status_code": last_status,
            }
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(1, remaining))
    details = _session_failure_details(
        failure_session,
        last_status=last_status,
        last_body_keys=last_body_keys,
        attempts=attempts,
        last_fetch_error=last_fetch_error,
    )
    raise BrowserRegistrationError(_session_failure_code(last_error_marker, last_status, last_fetch_error), details)


def _session_payload(
    session: PlaywrightBrowserSession,
    chat_base: str,
    email: str,
    *,
    timeout_seconds: int = 90,
) -> dict[str, Any]:
    # Selenium/Roxy performs the callback/window selection inside fetch_json;
    # keep the generic session loop origin-safe by letting that adapter own the
    # final navigation instead of forcing a second page.goto here.
    return _poll_session(
        lambda url, timeout_ms: _fetch_session_endpoint(session, url, timeout_ms),
        chat_base=chat_base,
        email=email,
        timeout_seconds=timeout_seconds,
        default_timeout=90,
        failure_session=session,
        on_fetch_error=lambda: _select_live_page(session),
    )


def _session_payload_in_page(
    page: Any,
    chat_base: str,
    email: str,
    *,
    timeout_seconds: int = 30,
    min_token_iat: float = 0.0,
) -> dict[str, Any]:
    """Poll ``/api/auth/session`` through the browser page's own fetch.

    Post-2FA token refresh must originate from the cloud browser, not the
    local Playwright request context or curl. ``min_token_iat`` skips cached
    cookie-embedded ATs minted before the given timestamp.
    """
    return _poll_session(
        lambda url, timeout_ms: _fetch_session_in_page(page, url, timeout_ms),
        chat_base=chat_base,
        email=email,
        timeout_seconds=timeout_seconds,
        default_timeout=30,
        min_token_iat=min_token_iat,
    )


def _browser_diagnostics(page: Any, driver: str) -> dict[str, Any]:
    diagnostics = {"driver": driver, "url_host": "", "url_path": "", "title": ""}
    try:
        parsed = urlsplit(str(page.url or ""))
        diagnostics["url_host"] = str(parsed.hostname or "")
        diagnostics["url_path"] = str(parsed.path or "")[:120]
    except Exception as exc:
        logger.debug("browser flow session diagnostic ignored: %s", exc)
    try:
        diagnostics["title"] = dom_fields._safe_text(page.title())[:120]
    except Exception as exc:
        logger.debug("browser flow session diagnostic ignored: %s", exc)
    # Record bounded DOM landmarks, never page content, cookies, or tokens.
    # These fields distinguish a slow SPA transition from a wrong page or
    # challenge when a selector-based state probe times out.
    try:
        state = page.evaluate(
            """() => ({
                ready_state: document.readyState || '',
                email_inputs: document.querySelectorAll(
                    "input[type=email], input[name=email], input[name=username], input#email-input, input[autocomplete=email]"
                ).length,
                password_inputs: document.querySelectorAll("input[type=password]").length,
                verification_inputs: document.querySelectorAll(
                    "input[inputmode=numeric], input[autocomplete=one-time-code], input[name*=code i]"
                ).length,
                buttons: document.querySelectorAll("button").length,
                challenge: !!document.querySelector(
                    "iframe[src*='challenge'], iframe[src*='turnstile'], [data-testid*='challenge'], .cf-turnstile"
                ),
                auth_path: /\\/auth\\//i.test(location.pathname || ''),
                chat_path: /chatgpt\\.com/i.test(location.host || '') && !/\\/auth\\//i.test(location.pathname || '')
            })"""
        )
        if isinstance(state, Mapping):
            # ``diagnostics`` was seeded with str values, so its inferred type
            # rejects the int/bool entries below; it is a heterogeneous audit bag.
            diagnostics: dict[str, Any] = dict(diagnostics)
            diagnostics.update(
                {
                    "ready_state": str(state.get("ready_state") or "")[:20],
                    "email_inputs": int(state.get("email_inputs") or 0),
                    "password_inputs": int(state.get("password_inputs") or 0),
                    "verification_inputs": int(state.get("verification_inputs") or 0),
                    "button_count": int(state.get("buttons") or 0),
                    "challenge_present": bool(state.get("challenge")),
                    "auth_path": bool(state.get("auth_path")),
                    "chat_path": bool(state.get("chat_path")),
                }
            )
    except Exception as exc:
        logger.debug("browser flow session diagnostic ignored: %s", exc)
    return diagnostics


def _safe_proxy_audit(metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Keep only non-sensitive proxy-pool audit fields in registration output."""
    _raw_value: object = metadata
    value: Mapping = _raw_value if isinstance(_raw_value, Mapping) else {}
    _raw_pool_index = value.get("pool_index")
    return {
        "pool_index": -1 if _raw_pool_index in (None, "") else int(_raw_pool_index),
        "expected_country": str(value.get("expected_country") or "").strip().upper(),
        "actual_country": str(value.get("actual_country") or "").strip().upper(),
        "scheme": str(value.get("scheme") or "").strip().lower(),
    }


def _post_registration_dwell(config: Mapping[str, Any]) -> float:
    """Keep the connected browser alive briefly after the first good AT probe."""
    _raw_registration: object = config.get("registration") if isinstance(config, Mapping) else {}
    registration = _raw_registration if isinstance(_raw_registration, Mapping) else {}
    cfg_dwell = str(registration.get("post_registration_dwell_seconds_range") or "").strip()
    env_dwell = os.environ.get("BROWSER302_POST_REG_DWELL", "").strip()
    raw = env_dwell if env_dwell else (cfg_dwell or "0,0")
    try:
        values = [float(item.strip()) for item in raw.replace(";", ",").split(",") if item.strip()]
        lo = values[0] if values else 0.0
        hi = values[1] if len(values) > 1 else lo
    except (TypeError, ValueError):
        lo = hi = 0.0
    lo, hi = max(0.0, lo), max(0.0, hi)
    if hi < lo:
        lo, hi = hi, lo
    seconds = random.uniform(lo, hi) if hi > lo else lo
    if seconds > 0:
        time.sleep(min(300.0, seconds))
    return seconds


def _browser_failure_class(code: str) -> str:
    if _NATIVE_BROWSER_FAILURE_CLASS is not None and (code is None or isinstance(code, str)):
        return _NATIVE_BROWSER_FAILURE_CLASS(code)
    value = str(code or "").lower()
    if "registration_cancelled" in value:
        return "cancelled"
    if any(marker in value for marker in ("rate_limited", "rate_limit")):
        return "rate_limit"
    if any(marker in value for marker in ("existing_account", "session_account_not_linked")):
        return "account"
    if any(marker in value for marker in ("otp_timeout", "otp_rejected", "mailbox", "email_otp")):
        return "mailbox"
    if any(
        marker in value
        for marker in (
            "identity_provider",
            "manual_challenge",
            "session_email_mismatch",
            "session_access_token_missing",
            "session_unauthorized",
            "session_forbidden",
            "session_access_denied",
            "session_oauth_callback_failed",
            "session_token_refresh_failed",
            "chatgpt_context_unavailable",
            "profile_",
            "passwordless_otp",
            "otp_restart_state",
            "registration_state_unknown",
            "email_verification",
            "email_field",
            "auth_state",
            # ``browser_email_value_mismatch`` (form_steps) means the email field kept
            # a different value than the address we typed, i.e. an unexpected page
            # state -- the same family as ``browser_email_field_not_editable``. It is
            # listed here so this lane agrees with ``failure_registry`` instead of
            # falling through to the blanket ``network`` default below.
            "email_value_mismatch",
        )
    ):
        return "auth_state"
    if "proxy_blocked" in value or "proxy_country_mismatch" in value:
        return "network"
    if any(
        marker in value
        for marker in (
            "dependency_missing",
            "api_key_missing",
            "workspace_id_missing",
            "profile_create_failed",
            "debug_address_missing",
            "session_endpoint_unavailable",
            "config",
            "unsupported",
        )
    ):
        return "configuration"
    return "network"


# ``page.evaluate`` is not governed by Playwright's default timeout, so an
# unresponsive backend-api endpoint used to be able to block a registration
# worker forever -- the same trap ``external_sessions.probe`` fell into before
# P2-3 gave it an in-page deadline.
_TOTP_FETCH_BUDGET_MS = 20_000


def _totp_now(secret: str) -> str:
    """Generate the current TOTP code with the shared lazy ``pyotp`` import."""
    import pyotp

    # PyOTP 2.12+ ships py.typed without listing TOTP in __all__; lookup via
    # getattr keeps pyright clean and preserves patch("pyotp.TOTP") test seams.
    return str(getattr(pyotp, "TOTP")(secret).now())


def _bind_totp_in_browser(
    page: Any,
    access_token: str,
    device_id: str,
    *,
    chat_base: str,
    budget_ms: int = _TOTP_FETCH_BUDGET_MS,
) -> dict[str, Any]:
    """Enroll and activate TOTP 2FA through the browser's fetch API.

    Routes the MFA enroll and activate HTTP requests through
    ``page.evaluate(fetch(...))`` so they carry the browser's real
    cookies, fingerprint, and Cloudflare clearance.  Returns a dict
    with ``ok``, ``totp_secret``, and optionally ``error``.

    ``budget_ms`` bounds the request *and* the JSON body read from inside the
    page (AbortController + deadline race), so a hung endpoint surfaces as a
    failed enrollment instead of a stuck worker.
    """
    chat_base = chat_base.rstrip("/")
    try:
        parsed_budget = int(budget_ms)
    except (TypeError, ValueError):
        parsed_budget = 0
    budget = parsed_budget if parsed_budget > 0 else _TOTP_FETCH_BUDGET_MS
    enroll_script = """
    async ([url, accessToken, deviceId, budgetMs]) => {
        const withDeadline = (promise, ms) => Promise.race([
            promise,
            new Promise((_, reject) => setTimeout(() => reject(new Error('deadline')), Math.max(1, ms))),
        ]);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), budgetMs);
        try {
            const r = await withDeadline(fetch(url, {
                method: "POST",
                headers: {
                    "Authorization": "Bearer " + accessToken,
                    "oai-device-id": deviceId,
                    "oai-language": (typeof navigator !== "undefined" && navigator.language) || "en-US",
                    "Content-Type": "application/json",
                },
                credentials: "include",
                body: JSON.stringify({"factor_type": "totp"}),
                signal: controller.signal,
            }), budgetMs);
            const data = await withDeadline(r.json(), budgetMs).catch(() => ({}));
            return {status: r.status, body: data};
        } catch (error) {
            return {status: 0, body: {}, error: String((error && error.message) || error || "fetch_failed")};
        } finally {
            clearTimeout(timer);
        }
    }
    """
    activate_script = """
    async ([url, accessToken, deviceId, code, sessionId, budgetMs]) => {
        const withDeadline = (promise, ms) => Promise.race([
            promise,
            new Promise((_, reject) => setTimeout(() => reject(new Error('deadline')), Math.max(1, ms))),
        ]);
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), budgetMs);
        try {
            const r = await withDeadline(fetch(url, {
                method: "POST",
                headers: {
                    "Authorization": "Bearer " + accessToken,
                    "oai-device-id": deviceId,
                    "oai-language": (typeof navigator !== "undefined" && navigator.language) || "en-US",
                    "Content-Type": "application/json",
                },
                credentials: "include",
                body: JSON.stringify({"code": code, "factor_type": "totp", "session_id": sessionId}),
                signal: controller.signal,
            }), budgetMs);
            const data = await withDeadline(r.json(), budgetMs).catch(() => ({}));
            return {status: r.status, body: data};
        } catch (error) {
            return {status: 0, body: {}, error: String((error && error.message) || error || "fetch_failed")};
        } finally {
            clearTimeout(timer);
        }
    }
    """
    try:
        enroll_result = page.evaluate(
            enroll_script,
            [f"{chat_base}/backend-api/accounts/mfa/enroll", access_token, device_id, budget],
        )
        if not isinstance(enroll_result, dict) or enroll_result.get("status") != 200:
            error_detail = str(enroll_result)[:300] if enroll_result else "no response"
            return {"ok": False, "error": f"browser_totp_enroll_failed: {error_detail}"}
        enroll_body = enroll_result.get("body") or {}
        secret = str(enroll_body.get("secret") or "").strip()
        session_id = str(enroll_body.get("session_id") or "").strip()
        if not secret or not session_id:
            return {"ok": False, "error": "browser_totp_enroll_missing_fields"}
        # Generate TOTP code and activate
        try:
            import pyotp

            # PyOTP 2.12+ ships py.typed without listing TOTP in __all__; lookup via
            # getattr keeps pyright clean and preserves patch("pyotp.TOTP") test seams.
            totp_code = getattr(pyotp, "TOTP")(secret).now()
        except ImportError:
            return {"ok": False, "error": "pyotp_not_installed", "totp_secret": secret}

        activate_result = page.evaluate(
            activate_script,
            [
                f"{chat_base}/backend-api/accounts/mfa/user/activate_enrollment",
                access_token,
                device_id,
                totp_code,
                session_id,
                budget,
            ],
        )
        if not isinstance(activate_result, dict) or activate_result.get("status") != 200:
            error_detail = str(activate_result)[:300] if activate_result else "no response"
            return {"ok": False, "error": f"browser_totp_activate_failed: {error_detail}", "totp_secret": secret}
        activate_body = activate_result.get("body") or {}
        if not activate_body.get("success"):
            return {
                "ok": False,
                "error": f"browser_totp_activate_not_successful: {activate_body}",
                "totp_secret": secret,
            }
        return {"ok": True, "totp_secret": secret}
    except Exception as exc:
        return {"ok": False, "error": f"browser_totp_exception: {type(exc).__name__}: {exc}"}
