"""通用 locator / 点击 / 文本原语。完全独立，不依赖本包其它模块。"""

from __future__ import annotations

import logging
import time
from ...kernel.native_loader import load_native_module
from ...kernel.sanitizer import sanitize_text
from ..base import BrowserRegistrationError
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit


_LOGGER = logging.getLogger(__name__)

_NATIVE_BROWSER_FLOW_DOM = load_native_module(
    "sms-registration-rs",
    "sms_registration_rs.browser_flow_dom",
    "RUST_ANYTHING_UNIT_BROWSER_FLOW_DOM",
)
_NATIVE_IS_OPENAI_AUTH_URL = getattr(_NATIVE_BROWSER_FLOW_DOM, "_is_openai_auth_url", None)
_NATIVE_UNEXPECTED_IDP = getattr(_NATIVE_BROWSER_FLOW_DOM, "_unexpected_identity_provider", None)
_NATIVE_SESSION_CONTEXT_CLOSED = getattr(_NATIVE_BROWSER_FLOW_DOM, "_session_context_closed", None)
_NATIVE_TERMINAL_SESSION_ERROR = getattr(_NATIVE_BROWSER_FLOW_DOM, "_terminal_session_error", None)

EMAIL_SELECTORS = (
    "input[type='email']",
    "input[name='email']",
    "input[name='username']",
    "input#email-input",
    "input[autocomplete='email']",
)
EDITABLE_EMAIL_SELECTOR = ", ".join(
    selector + ":visible:not(:disabled):not([readonly]):not([aria-disabled='true'])" for selector in EMAIL_SELECTORS
)


def _safe_text(value: Any) -> str:
    return sanitize_text(str(value or ""))[:500]


def _config_value(config: Mapping[str, Any], key: str, default: Any) -> Any:
    section = config.get("registration")
    return section.get(key, default) if isinstance(section, Mapping) else default


def _body_text(page) -> str:
    try:
        return str(page.locator("body").inner_text(timeout=2_000) or "").lower()
    except Exception:
        return ""


def _hard_proxy_block(page, body_text: str | None = None) -> bool:
    """Detect a terminal proxy/VPN block before waiting for signup controls."""
    text = _body_text(page) if body_text is None else body_text
    markers = (
        "unable to load site",
        "if you are using a vpn",
        "try turning it off",
        "access denied",
        "sorry, you have been blocked",
        "this website is using a security service",
    )
    return any(marker in text for marker in markers)


def _is_openai_auth_url(url: str) -> bool:
    if _NATIVE_IS_OPENAI_AUTH_URL is not None and (url is None or isinstance(url, str)):
        return _NATIVE_IS_OPENAI_AUTH_URL(url)
    parsed = urlsplit(str(url or ""))
    host = str(parsed.hostname or "").lower()
    return (
        host == "chatgpt.com" or host.endswith(".chatgpt.com") or host == "openai.com" or host.endswith(".openai.com")
    )


def _unexpected_identity_provider(url: str) -> bool:
    if _NATIVE_UNEXPECTED_IDP is not None and (url is None or isinstance(url, str)):
        return _NATIVE_UNEXPECTED_IDP(url)
    parsed = urlsplit(str(url or ""))
    return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and not _is_openai_auth_url(url)


def _first_visible(page, selectors: tuple[str, ...], timeout_ms: int = 5_000):
    # This is a total probe budget, not a fresh timeout for every fallback.
    per_selector_timeout = max(1, timeout_ms // max(1, len(selectors)))
    for selector in selectors:
        try:
            locator = page.locator(selector).first
            locator.wait_for(state="visible", timeout=per_selector_timeout)
            if locator.is_visible():
                return locator
        except Exception:
            continue
    return None


def _click_first_visible(page, selectors: tuple[str, ...], *, timeout_ms: int = 700) -> bool:
    """Click the first visible consent/onboarding control, if present."""
    if page is None:
        return False
    locator = _first_visible(page, selectors, timeout_ms=timeout_ms)
    if locator is None:
        return False
    try:
        locator.click(no_wait_after=True)
        return True
    except Exception:
        try:
            locator.click()
            return True
        except Exception:
            return False


def _click_continue(page) -> None:
    for label in ("Continue", "继续"):
        try:
            button = page.get_by_role("button", name=label, exact=True).first
            if button.is_visible(timeout=1_000):
                button.click(no_wait_after=True)
                return
        except Exception:
            continue
    button = _first_visible(
        page,
        (
            "input[type='submit'][value='Continue']",
            "input[type='submit'][value='继续']",
        ),
    )
    if button is not None:
        button.click(no_wait_after=True)
        return
    # The auth UI is localized and has changed button copy several times.  A
    # structural form submit is a safer fallback than depending on visible
    # English/Chinese text.
    try:
        submitted = page.evaluate(r"""() => {
          const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
            && getComputedStyle(el).visibility !== 'hidden'
            && getComputedStyle(el).display !== 'none'
            && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
          const bad = /google|apple|microsoft|github|facebook|oauth|sso|oidc|authorize|consent|social|provider|idp/i;
          const text = el => [el.id, el.name, el.type, el.value, el.className,
            el.getAttribute('aria-label'), el.getAttribute('data-testid'), el.getAttribute('href'),
            el.getAttribute('action'), el.getAttribute('data-provider'), el.getAttribute('data-idp')]
            .filter(Boolean).join(' ');
          const forms = [...document.querySelectorAll('form')].filter(visible);
          for (const form of forms) {
            if (bad.test(text(form))) continue;
            const controls = [...form.querySelectorAll('input,select,textarea')].filter(visible);
            if (!controls.length) continue;
            const submit = [...form.querySelectorAll('button[type=submit],input[type=submit]')]
              .find(el => visible(el) && !bad.test(text(el)));
            if (submit) {
              const r = typeof submit.getBoundingClientRect === 'function' ? submit.getBoundingClientRect() : null;
              if (r && r.width >= 4 && r.height >= 4) {
                return { ok: true, x: Math.round(r.left + r.width * (0.32 + Math.random() * 0.36)), y: Math.round(r.top + r.height * (0.32 + Math.random() * 0.36)) };
              }
              submit.click();
              return true;
            }
            if (typeof form.requestSubmit === 'function') { form.requestSubmit(); return true; }
          }
          const submit = [...document.querySelectorAll('button[type=submit],input[type=submit]')]
            .filter(el => visible(el) && !bad.test(text(el)));
          if (submit.length === 1) {
            const r = typeof submit[0].getBoundingClientRect === 'function' ? submit[0].getBoundingClientRect() : null;
            if (r && r.width >= 4 && r.height >= 4) {
              return { ok: true, x: Math.round(r.left + r.width * (0.32 + Math.random() * 0.36)), y: Math.round(r.top + r.height * (0.32 + Math.random() * 0.36)) };
            }
            submit[0].click();
            return true;
          }
          return false;
        }""")
        # pi-lens-ignore: no-identity-operator-on-literals
        if submitted is True:
            return
        if isinstance(submitted, Mapping) and submitted.get("ok"):
            sx = submitted.get("x")
            sy = submitted.get("y")
            mouse = getattr(page, "mouse", None)
            if (
                isinstance(sx, (int, float))
                and isinstance(sy, (int, float))
                and mouse is not None
                and not type(page).__module__.startswith("unittest.mock")
            ):
                mouse.click(float(sx), float(sy))
            return
    except Exception as exc:
        _LOGGER.debug("dom probe ignored: %s", exc)


def _click_passwordless_otp(page) -> bool:
    """Use an explicit one-time-code action on password screens when offered."""
    try:
        result = page.evaluate("""() => {
          const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
            && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
            && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
          const norm = value => String(value || '').replace(/\\s+/g, '').toLowerCase();
          const candidates = [...document.querySelectorAll('button,a,[role=button],[role=link],input[type=submit]')].filter(visible);
          const target = candidates.find(el => {
            const attrs = [el.name, el.value, el.id, el.getAttribute('data-testid'), el.getAttribute('aria-label'), el.textContent].join(' ').toLowerCase();
            const text = norm(el.textContent || el.value || '');
            return (attrs.includes('passwordless') && /otp|one.?time|code/.test(attrs))
              || /one.?time.*code|code.*one.?time|passwordless.*otp|一次性验证码|一次性驗證碼|メールでコード|認証コード/.test(text);
          });
          if (!target) return false;
          const r = typeof target.getBoundingClientRect === 'function' ? target.getBoundingClientRect() : null;
          if (r && r.width >= 4 && r.height >= 4) {
            return { ok: true, x: Math.round(r.left + r.width * (0.32 + Math.random() * 0.36)), y: Math.round(r.top + r.height * (0.32 + Math.random() * 0.36)) };
          }
          target.click();
          return true;
        }""")
        # Playwright returns a boolean here.  Do not accept arbitrary truthy
        # adapter/mock objects, otherwise a failed probe can be mistaken for
        # a successful passwordless transition and consume the mailbox OTP.
        # pi-lens-ignore: no-identity-operator-on-literals
        if result is True:
            return True
        if isinstance(result, Mapping) and result.get("ok"):
            tx = result.get("x")
            ty = result.get("y")
            mouse = getattr(page, "mouse", None)
            if (
                isinstance(tx, (int, float))
                and isinstance(ty, (int, float))
                and mouse is not None
                and not type(page).__module__.startswith("unittest.mock")
            ):
                mouse.click(float(tx), float(ty))
            return True
        return False
    except Exception:
        return False


def _click_resend(page) -> bool:
    # Stable intent/value attributes take precedence over localized text.
    button = _first_visible(
        page,
        (
            "button[name='intent'][value='resend']",
            "input[name='intent'][value='resend']",
            "button[data-testid*='resend' i]",
            "button:has-text('Resend')",
            "button:has-text('Send again')",
            "button:has-text('重新发送')",
            "a:has-text('Resend')",
        ),
    )
    if button is None:
        return False
    button.click(no_wait_after=True)
    return True


def _otp_fields(page):
    selectors = (
        "input[autocomplete='one-time-code']",
        "input[name='code']",
        "input[inputmode='numeric']",
        "input[type='tel']",
        "input[name*='code' i]",
        "input[aria-label*='code' i]",
    )
    for selector in selectors:
        try:
            fields = page.locator(selector)
            count = fields.count()
            for index in range(count):
                if fields.nth(index).is_visible():
                    return fields
        except Exception:
            continue
    return None


def _otp_page_state(page) -> dict[str, Any]:
    """Capture OTP DOM state without exposing the code itself."""
    try:
        return (
            page.evaluate("""() => ({
          url: location.href,
          inputs: [...document.querySelectorAll('input')].map(el => ({
            type: el.getAttribute('type') || '', name: el.getAttribute('name') || '',
            autocomplete: el.getAttribute('autocomplete') || '', inputmode: el.getAttribute('inputmode') || '',
            aria_invalid: el.getAttribute('aria-invalid') || '', has_value: !!el.value
          })),
          buttons: [...document.querySelectorAll('button,a,[role=button],input[type=submit]')].map(el => ({
            name: el.getAttribute('name') || '', value: el.getAttribute('value') || '',
            testid: el.getAttribute('data-testid') || '', disabled: !!el.disabled
          })),
          errors: [...document.querySelectorAll('[aria-invalid=true],[role=alert],[class*=error i]')]
            .map(el => (el.innerText || el.textContent || '').trim()).filter(Boolean).slice(0, 10)
        })""")
            or {}
        )
    except Exception:
        return {}


def _session_error_marker(body: Mapping[str, Any]) -> str:
    """Return a small, non-secret error marker from a session response."""
    values: list[str] = []
    for key in ("error", "code", "name", "message", "type"):
        value = body.get(key)
        if isinstance(value, Mapping):
            values.extend(str(value.get(item) or "") for item in ("error", "code", "name", "message", "type"))
        elif isinstance(value, (str, int)):
            values.append(str(value))
    return " ".join(item.strip().lower() for item in values if item and item.strip())[:200]


def _session_context_closed(value: str) -> bool:
    if _NATIVE_SESSION_CONTEXT_CLOSED is not None and (value is None or isinstance(value, str)):
        return _NATIVE_SESSION_CONTEXT_CLOSED(value)
    text = str(value or "").lower()
    return any(
        marker in text
        for marker in (
            "target page, context or browser has been closed",
            "target closed",
            "context closed",
            "browser has been closed",
            "no such window",
            "invalid session id",
            "session deleted because of page crash",
            "nosuchwindowexception",
            "invalidsessionidexception",
            "targetclosederror",
        )
    )


def _terminal_session_error(status: int, error_marker: str) -> str:
    if (
        _NATIVE_TERMINAL_SESSION_ERROR is not None
        and isinstance(status, (int, float))
        and not isinstance(status, bool)
        and (error_marker is None or isinstance(error_marker, str))
    ):
        return _NATIVE_TERMINAL_SESSION_ERROR(status, error_marker)
    marker = str(error_marker or "").lower().replace("_", "").replace("-", "").replace(" ", "")
    if "oauthaccountnotlinked" in marker:
        return "browser_session_account_not_linked"
    if "accessdenied" in marker:
        return "browser_session_access_denied"
    if "sessionrequired" in marker:
        return "browser_session_unauthorized"
    if "refreshaccesstokenerror" in marker:
        return "browser_session_token_refresh_failed"
    if any(value in marker for value in ("oauthcallback", "oauthcreateaccount", "emailcreateaccount")):
        return "browser_session_oauth_callback_failed"
    if status == 429:
        return "browser_session_rate_limited"
    if status == 401:
        return "browser_session_unauthorized"
    if status == 403:
        return "browser_session_forbidden"
    if status in {404, 405}:
        return "browser_session_endpoint_unavailable"
    return ""


def _browser_heartbeat(browser: Any, page: Any) -> Any:
    """Keep cloud sessions active and recover a replacement page target.

    Cross-origin navigation commits briefly tear down execution contexts, so a
    single TargetClosedError during navigation is not proof of a dead browser:
    give target selection/evaluate a short grace window before failing.
    """
    select_page = getattr(browser, "select_live_page", None)
    last_exc: Exception | None = None
    candidate: Any = page
    for attempt in range(4):
        if attempt:
            time.sleep(0.6)
        try:
            if callable(select_page):
                candidate = select_page() or candidate
            if candidate is None:
                continue
            candidate.evaluate("() => ({host: location.hostname, ready: document.readyState})")
            return candidate
        except Exception as exc:
            last_exc = exc
            if not _session_context_closed(f"{type(exc).__name__}: {exc}") and candidate is not None:
                return candidate
            _LOGGER.debug("dom heartbeat probe %s/4 ignored: %s", attempt + 1, exc)
    raise BrowserRegistrationError(
        "browser_session_context_closed",
        type(last_exc).__name__ if last_exc is not None else "page_missing",
    ) from last_exc


def _page_is_alive(page: Any) -> bool:
    """Return True unless the page is definitively gone.

    Decides whether an OTP retry should merely resend the code or rebuild the
    whole email step.  Only an explicit crash / close marker counts as dead:
    a transient evaluate failure (navigation in flight, stub page) must not
    force a costly full-flow rebuild, so a live page keeps the historical
    resend-only behaviour.
    """
    if page is None:
        return False
    try:
        page.evaluate("() => 1")
        return True
    except Exception as exc:
        return not _session_context_closed(f"{type(exc).__name__}: {exc}")


def _prepare_session_page(browser: Any, page: Any, timeout_seconds: int) -> Any:
    """Give the natural OAuth callback a bounded grace period before session polling."""
    ensure_context = getattr(browser, "ensure_chatgpt_context", None)
    if callable(ensure_context):
        try:
            ensure_context(auto_jump_wait=min(15, max(0, int(timeout_seconds or 0))))
        except Exception:
            # `_session_payload` owns retry/classification.  A failed proactive
            # navigation here must not turn a transient callback delay terminal.
            pass
    return getattr(browser, "page", None) or page
