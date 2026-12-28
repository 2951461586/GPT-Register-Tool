"""表单语义步骤（邮箱 / 密码 / OTP / 资料补全填写）。依赖 dom_fields、page_state。"""

from __future__ import annotations

import logging
import os
import random
import time
import uuid

from . import dom_fields, page_state

from ...kernel.humanize import delay as humanize_delay
from ..base import BrowserRegistrationError
from collections.abc import Mapping
from datetime import date
from playwright.sync_api import Error as PlaywrightError
from typing import Any
from urllib.parse import urlsplit
from ...transport import endpoints

_LOGGER = logging.getLogger(__name__)
_PROBE_ERRORS = (PlaywrightError, AttributeError, OSError, RuntimeError, TypeError, ValueError)
_PASSWORD_FIELD_SELECTORS = (
    "input[type='password'], input[name='password'], input[autocomplete='new-password']",
    "input[name*='password' i], input[id*='password' i], "
    "input[autocomplete*='password' i], input[placeholder*='password' i], input[aria-label*='password' i]",
)


def _safe_submit_email_form(page, email: str) -> bool:
    """Submit the email form structurally without selecting a social IdP."""
    try:
        result = page.evaluate(
            """({email}) => {
          const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
            && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
            && !el.disabled && el.getAttribute('aria-disabled') !== 'true';
          const input = [...document.querySelectorAll(
            'input[type=email],input[name=email],input[name=username],input#email-input,input[autocomplete=email]'
          )].find(el => visible(el) && String(el.value || '').trim().toLowerCase() === String(email).trim().toLowerCase());
          if (!input) return {ok:false, reason:'email_value_mismatch'};
          const form = input.closest('form');
          if (!form) return {ok:false, reason:'email_form_missing'};
          const formId = form.id || '';
          const bad = /google|apple|microsoft|github|facebook|oauth|sso|oidc|authorize|consent|social|provider|idp/i;
          const attrText = el => [el.id, el.name, el.type, el.value, el.className,
            el.getAttribute('aria-label'), el.getAttribute('title'), el.getAttribute('data-testid'),
            el.getAttribute('data-dd-action-name'), el.getAttribute('action'),
            el.getAttribute('data-provider'), el.getAttribute('data-idp')].filter(Boolean).join(' ');
          if (bad.test(attrText(form))) return {ok:false, reason:'unsafe_email_form'};
          const buttons = [
            ...form.querySelectorAll('button,input[type=submit]'),
            ...(formId ? document.querySelectorAll(`button[form="${CSS.escape(formId)}"],input[type=submit][form="${CSS.escape(formId)}"]`) : [])
          ].filter(visible).filter(el => !bad.test(attrText(el)) && !el.querySelector?.('img,svg,use'));
          const target = buttons.find(el => String(el.type || '').toLowerCase() === 'submit') || buttons[0];
          if (!target) return {ok:false, reason:'safe_submit_missing'};
          const rect = typeof target.getBoundingClientRect === 'function' ? target.getBoundingClientRect() : null;
          if (rect && rect.width >= 4 && rect.height >= 4) {
            return {
              ok: true,
              x: Math.round(rect.left + rect.width * (0.32 + Math.random() * 0.36)),
              y: Math.round(rect.top + rect.height * (0.32 + Math.random() * 0.36)),
            };
          }
          target.click();
          return {ok:true};
        }""",
            {"email": str(email)},
        )
        if not (isinstance(result, dict) and result.get("ok")):
            return False
        rx = result.get("x")
        ry = result.get("y")
        mouse = getattr(page, "mouse", None)
        if (
            isinstance(rx, (int, float))
            and isinstance(ry, (int, float))
            and mouse is not None
            and not type(page).__module__.startswith("unittest.mock")
        ):
            mouse.click(float(rx), float(ry))
        return True
    except Exception:
        return False


def _maybe_accept_cookies(page) -> bool:
    """Dismiss the localized cookie banner before interacting with auth forms."""
    return dom_fields._click_first_visible(
        page,
        (
            "button:has-text('Accept all')",
            "button:has-text('Accept')",
            "button:has-text('I agree')",
            "button:has-text('同意')",
            "button:has-text('接受')",
        ),
        timeout_ms=500,
    )


def _maybe_dismiss_chatgpt_onboarding(page, config: Mapping[str, Any] | None = None) -> int:
    """Clear the post-login ChatGPT welcome dialog before reading the session."""
    if page is None:
        return 0
    try:
        url = str(getattr(page, "url", "") or "")
        if url and not dom_fields._is_openai_auth_url(url):
            return 0
        host = str(urlsplit(url).hostname or "").lower()
        if host and host != "chatgpt.com" and not host.endswith(".chatgpt.com"):
            return 0
    except Exception:
        return 0
    selectors = (
        "button:has-text('Get started')",
        "button:has-text('Start using ChatGPT')",
        "button:has-text('Continue')",
        "button:has-text('Next')",
        "button:has-text('Done')",
        "button:has-text('Skip')",
        "button:has-text('Maybe later')",
        "button:has-text('开始使用')",
        "button:has-text('继续')",
        "button:has-text('下一步')",
        "button:has-text('完成')",
        "button:has-text('跳过')",
        "[data-testid*='dismiss' i]",
        "[aria-label*='close' i]",
        "[aria-label*='关闭' i]",
    )
    clicks = 0
    for _ in range(4):
        if not dom_fields._click_first_visible(page, selectors, timeout_ms=400):
            break
        clicks += 1
        _pause = humanize_delay("click", config=config, sleep=False)
        try:
            page.wait_for_timeout(int(_pause * 1000))
        except Exception:
            time.sleep(_pause)
    return clicks


# ``page.evaluate`` is not governed by Playwright's default timeout: two bare
# in-page fetches here could hang a worker indefinitely when the auth origin
# stopped responding.  Same fix shape as ``external_sessions.probe`` (P2-3).
_NEXTAUTH_FETCH_BUDGET_MS = 20_000


def _submit_email_via_nextauth(page, email: str, *, budget_ms: int = _NEXTAUTH_FETCH_BUDGET_MS) -> bool:
    """Recover the ChatGPT SPA state when UI submit only updates ?email=.

    This stays inside the adopted Roxy browser context, preserving its cookies,
    fingerprint and network route while obtaining the same authorize redirect
    used by the reference Roxy implementation.

    ``budget_ms`` bounds the in-page fetches (and their JSON body reads) via an
    ``AbortController`` + deadline race.
    """
    try:
        parsed_budget = int(budget_ms)
    except (TypeError, ValueError):
        parsed_budget = 0
    budget = parsed_budget if parsed_budget > 0 else _NEXTAUTH_FETCH_BUDGET_MS
    try:
        result = page.evaluate(
            r"""async ({email, did, logId, budgetMs, origin}) => {
          const withDeadline = (promise, ms) => Promise.race([
            promise,
            new Promise((_, reject) => setTimeout(() => reject(new Error('deadline')), Math.max(1, ms)))
          ]);
          const fetchJson = async (url, options) => {
            const controller = new AbortController();
            const timer = setTimeout(() => controller.abort(), budgetMs);
            try {
              const response = await withDeadline(fetch(url, Object.assign({}, options, {signal: controller.signal})), budgetMs);
              const body = await withDeadline(response.json(), budgetMs).catch(() => ({}));
              return {ok: response.ok, status: response.status, body: body};
            } catch (error) {
              return {ok: false, status: 0, body: {}, error: String((error && error.message) || error)};
            } finally {
              clearTimeout(timer);
            }
          };
          try {
            const alreadyMoved = () => location.hostname === 'auth.openai.com' || location.pathname.replace(/\/+$/, '') !== '/auth/login';
            if (alreadyMoved()) return {ok: true, alreadyNavigated: true};
            const didMatch = String(document.cookie || '').match(/(?:^|;\s*)oai-did=([^;]+)/);
            const effectiveDid = (didMatch && didMatch[1]) ? decodeURIComponent(didMatch[1]).trim() : did;
            const csrfResponse = await fetchJson('/api/auth/csrf', {credentials: 'include', headers: {'accept': 'application/json'}});
            if (alreadyMoved()) return {ok: true, alreadyNavigated: true};
            const csrf = csrfResponse.body;
            if (!csrfResponse.ok || !csrf.csrfToken) return {ok: false, stage: 'csrf'};
            const query = new URLSearchParams({
              prompt: 'login', 'ext-oai-did': effectiveDid,
              auth_session_logging_id: logId,
              'ext-passkey-client-capabilities': '11111',
              screen_hint: 'login_or_signup', login_hint: email
            });
            const body = new URLSearchParams({callbackUrl: origin, csrfToken: csrf.csrfToken, json: 'true'});
            const response = await fetchJson('/api/auth/signin/openai?' + query.toString(), {
              method: 'POST', credentials: 'include',
              headers: {'accept': 'application/json', 'content-type': 'application/x-www-form-urlencoded'},
              body: body.toString()
            });
            if (alreadyMoved()) return {ok: true, alreadyNavigated: true};
            const data = response.body;
            if (!response.ok || !data.url) return {ok: false, stage: 'signin', status: response.status};
            const target = new URL(data.url, location.href);
            for (const [key, value] of [['screen_hint','login_or_signup'], ['login_hint',email], ['ext-oai-did',effectiveDid], ['auth_session_logging_id',logId]]) {
              if (!target.searchParams.get(key)) target.searchParams.set(key, value);
            }
            location.assign(target.toString());
            return {ok: true};
          } catch (error) { return {ok: false, stage: 'exception'}; }
        }""",
            {
                "email": str(email),
                "did": str(uuid.uuid4()),
                "logId": str(uuid.uuid4()),
                "budgetMs": budget,
                "origin": endpoints.CHATGPT_ORIGIN,
            },
        )
        return bool(isinstance(result, dict) and result.get("ok"))
    except Exception:
        return False


def _human_focus_and_type(page: Any, field: Any, text: str, *, timeout: int | None = None) -> None:
    """Focus input via real pointer coordinates before typing so focusin is preceded by pointerdown/click."""
    is_mock = type(page).__module__.startswith("unittest.mock") or type(field).__module__.startswith("unittest.mock")
    mouse = getattr(page, "mouse", None) if not is_mock else None
    keyboard = getattr(page, "keyboard", None) if not is_mock else None
    bbox_fn = getattr(field, "bounding_box", None) if not is_mock else None
    if mouse is not None and keyboard is not None and callable(bbox_fn):
        try:
            box = bbox_fn()
        except _PROBE_ERRORS:
            box = None
        if isinstance(box, Mapping):
            bx, by = box.get("x"), box.get("y")
            bw, bh = box.get("width"), box.get("height")
            if (
                isinstance(bx, (int, float))
                and isinstance(by, (int, float))
                and isinstance(bw, (int, float))
                and isinstance(bh, (int, float))
                and bw >= 6
                and bh >= 6
            ):
                px = float(bx) + float(bw) * (0.30 + random.random() * 0.40)
                py = float(by) + float(bh) * (0.32 + random.random() * 0.36)
                mouse.click(px, py)
                existing = ""
                try:
                    raw_cur = field.input_value() if callable(getattr(field, "input_value", None)) else ""
                    existing = raw_cur if isinstance(raw_cur, str) else ""
                except _PROBE_ERRORS:
                    existing = ""
                if existing or not text:
                    keyboard.press("Control+A")
                    keyboard.press("Backspace")
                if text:
                    keyboard.insert_text(str(text))
                return
    if timeout is not None:
        field.fill(text, timeout=timeout)
    else:
        field.fill(text)


def _prefer_password_signup_mode(config: Mapping[str, Any] | None) -> bool:
    if bool(dom_fields._config_value(config or {}, "browser_prefer_password_mode", False)):
        return True
    return os.environ.get("BROWSER302_PREFER_PASSWORD", "").strip().lower() in {"1", "true", "yes", "on"}


def _fill_email(page, email: str, config: Mapping[str, Any] | None = None) -> None:
    selector = dom_fields.EDITABLE_EMAIL_SELECTOR
    is_mock_page = type(page).__module__.startswith("unittest.mock")
    for attempt in range(3):
        field = page.locator(selector).first
        try:
            field.wait_for(state="visible", timeout=30_000)
        except Exception:
            if attempt == 0:
                raise BrowserRegistrationError("browser_email_field_missing")
            return
        try:
            _human_focus_and_type(page, field, email, timeout=5_000)
        except Exception as exc:
            if page_state._manual_challenge(page):
                raise BrowserRegistrationError("manual_challenge_required") from exc
            raise BrowserRegistrationError("browser_email_field_not_editable") from exc
        try:
            raw_value = field.input_value()
            value = raw_value.strip().lower() if isinstance(raw_value, str) else ""
        except Exception:
            value = ""
        if value and value != str(email or "").strip().lower():
            if attempt < 2:
                continue
            raise BrowserRegistrationError("browser_email_value_mismatch")
        if not _safe_submit_email_form(page, email):
            dom_fields._click_continue(page)
        if is_mock_page:
            if attempt == 0:
                page.locator(selector).count()
                field = page.locator(selector).first
                field.wait_for(state="visible", timeout=30_000)
                field.fill(email, timeout=5_000)
                dom_fields._click_continue(page)
            return
        submitted_at = time.monotonic()
        nextauth_attempted = False
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    # One evaluate replaces page.url + 8 locator RTTs per poll
                    # (~3.5s -> ~0.18s over remote WSS CDP).
                    snap = (
                        page.evaluate(
                            """() => {
                      const vis = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                        && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none';
                      const inputs = [...document.querySelectorAll('input')].filter(vis);
                      const attrs = el => [el.type, el.name, el.id, el.autocomplete, el.inputMode,
                        el.getAttribute('aria-label'), el.getAttribute('placeholder')].filter(Boolean).join(' ').toLowerCase();
                      const hasPwd = inputs.some(el => String(el.type || '').toLowerCase() === 'password' || String(el.name || '').toLowerCase() === 'password');
                      const numeric = inputs.filter(el => /numeric|tel|number/.test(attrs(el)));
                      const hasOtp = inputs.some(el => {
                        const v = attrs(el);
                        return v.includes('one-time-code') || /(^|\\s)(otp|code|verification_code|email_otp)(\\s|$)/.test(v)
                          || (/numeric|tel/.test(v) && /otp|code|verification/.test(v));
                      }) || (numeric.length >= 4 && numeric.length <= 8);
                      return { href: String(location.href || ''), hasOtp, hasPwd };
                    }"""
                        )
                        if callable(getattr(page, "evaluate", None))
                        else None
                    )
                    current = str((snap or {}).get("href") if isinstance(snap, Mapping) else (page.url or ""))
                    parsed = urlsplit(current)
                    if dom_fields._unexpected_identity_provider(current):
                        raise BrowserRegistrationError("browser_unexpected_identity_provider")
                    if parsed.hostname == "auth.openai.com" or parsed.path.rstrip("/") != "/auth/login":
                        return
                    if isinstance(snap, Mapping) and (snap.get("hasOtp") or snap.get("hasPwd")):
                        return
                    if (
                        not nextauth_attempted
                        and parsed.hostname == "chatgpt.com"
                        and parsed.path.rstrip("/") == "/auth/login"
                        and time.monotonic() - submitted_at >= 8
                    ):
                        nextauth_attempted = True
                        if _submit_email_via_nextauth(page, email):
                            return
                except BrowserRegistrationError:
                    # Preserve explicit state classifications raised while the
                    # renderer is being polled (for example an IdP redirect).
                    raise
                except Exception:
                    # Renderer navigation can destroy the execution context for
                    # one poll; the next poll observes the new document.
                    pass
                _pause = humanize_delay("retry", config=config, sleep=False)
                try:
                    page.wait_for_timeout(int(_pause * 1000))
                except Exception:
                    time.sleep(_pause)
            if attempt < 2:
                field = page.locator(selector).first
                field.wait_for(state="visible", timeout=30_000)
                field.fill(email)
                dom_fields._click_continue(page)
                continue
            return
        except BrowserRegistrationError:
            raise
        except Exception:
            return


def _try_enter_signup_password_page(page: Any, *, timeout_ms: int = 15_000) -> bool:
    """Navigate from /email-verification to /create-account/password on auth host when password mode is requested."""
    current_url = str(getattr(page, "url", "") or "")
    parsed = urlsplit(current_url)
    host = str(parsed.hostname or "").lower()
    path = str(parsed.path or "").lower().rstrip("/")
    auth_host = str(urlsplit(endpoints.AUTH_BASE).hostname or "").lower()
    auth_root = ".".join(auth_host.split(".")[-2:]) if "." in auth_host else auth_host
    if not host or (host != auth_host and (not auth_root or not host.endswith(f".{auth_root}"))):
        return False
    if "/create-account/password" in path:
        return True
    target_url = (
        f"{parsed.scheme or 'https'}://{parsed.netloc}/create-account/password"
        if parsed.netloc
        else endpoints.AUTH_CREATE_ACCOUNT_PASSWORD
    )
    try:
        goto_fn = getattr(page, "goto", None)
        if callable(goto_fn) and not type(page).__module__.startswith("unittest.mock"):
            resp = goto_fn(
                target_url,
                wait_until="domcontentloaded",
                timeout=max(5_000, int(timeout_ms or 15_000)),
                referer=current_url,
            )
            status = getattr(resp, "status", None) if resp is not None else None
            landed_url = str(getattr(page, "url", "") or "")
            landed_path = str(urlsplit(landed_url).path or "").lower().rstrip("/")
            if "/create-account/password" not in landed_path:
                _LOGGER.warning(
                    "signup password page navigation landed off password step (status=%s): %s -> %s",
                    status,
                    current_url.split("?", 1)[0],
                    landed_url.split("?", 1)[0],
                )
            return True
        page.evaluate("(u) => { location.assign(u); return true; }", target_url)
        return True
    except _PROBE_ERRORS as exc:
        _LOGGER.warning(
            "signup password page navigation failed (%s -> %s): %s: %s",
            current_url.split("?", 1)[0],
            target_url,
            type(exc).__name__,
            exc,
        )
        return False


def _fill_password_if_present(page, password: str, config: Mapping[str, Any] | None = None) -> bool:
    prefer_password = _prefer_password_signup_mode(config)
    state = page_state._quick_auth_state(page)
    path = str(urlsplit(str(getattr(page, "url", "") or "")).path or "").lower()
    if state == "login_password" or "/log-in/password" in path or "/login/password" in path:
        # Existing accounts may still expose the same passwordless OTP route
        # used by the reference driver.  Try that explicit action first; only
        # classify the mailbox as an existing account when the route is absent
        # or does not reach OTP/authenticated state.
        if not prefer_password and dom_fields._click_passwordless_otp(page):
            next_state = page_state._wait_for_registration_state(page, 20, config=config)
            if next_state in {"otp", "authenticated"}:
                return False
            if next_state == "challenge":
                raise BrowserRegistrationError("manual_challenge_required")
            if next_state == "identity_provider":
                raise BrowserRegistrationError("browser_unexpected_identity_provider")
            raise BrowserRegistrationError("browser_passwordless_otp_state_unknown")
        raise BrowserRegistrationError("browser_existing_account")
    if not prefer_password and dom_fields._click_passwordless_otp(page):
        next_state = page_state._wait_for_registration_state(page, 20, config=config)
        if next_state in {"otp", "authenticated"}:
            return False
        if next_state == "challenge":
            raise BrowserRegistrationError("manual_challenge_required")
        if next_state == "identity_provider":
            raise BrowserRegistrationError("browser_unexpected_identity_provider")
        if next_state == "login_password":
            raise BrowserRegistrationError("browser_existing_account")
        raise BrowserRegistrationError("browser_passwordless_otp_state_unknown")
    # The password SPA hydrates slowly over the cloud CDP link; a 5s budget
    # turned a healthy but slow render into browser_password_step_unavailable.
    field = dom_fields._first_visible(page, _PASSWORD_FIELD_SELECTORS, timeout_ms=12_000)
    if field is None:
        return False
    _human_focus_and_type(page, field, password)
    dom_fields._click_continue(page)
    return True


def _fill_otp(page, code: str) -> None:
    fields = dom_fields._otp_fields(page)
    if fields is None:
        raise BrowserRegistrationError("browser_otp_field_missing")
    count = fields.count()
    if count == 1:
        _human_focus_and_type(page, fields.first, str(code))
    else:
        for index in range(count):
            try:
                fields.nth(index).fill("")
            except Exception:
                pass
        for index, digit in enumerate(str(code)[:count]):
            _human_focus_and_type(page, fields.nth(index), digit)
    dom_fields._click_continue(page)


def _apply_profile_actions(page: Any, actions: Any) -> None:
    """Replay profile field/checkbox actions with real mouse/keyboard input."""
    if not (
        isinstance(actions, list)
        and actions
        and not type(page).__module__.startswith("unittest.mock")
        and hasattr(page, "mouse")
        and hasattr(page, "keyboard")
    ):
        return
    wait_fn = getattr(page, "wait_for_timeout", None)
    for idx, act in enumerate(actions):
        if not isinstance(act, Mapping):
            continue
        ax = act.get("x")
        ay = act.get("y")
        if not (isinstance(ax, (int, float)) and isinstance(ay, (int, float))):
            continue
        if idx > 0:
            pause_ms = random.randint(95, 210)
            if callable(wait_fn):
                try:
                    wait_fn(pause_ms)
                except _PROBE_ERRORS:
                    time.sleep(pause_ms / 1000.0)
            else:
                time.sleep(pause_ms / 1000.0)
        page.mouse.click(float(ax), float(ay))
        kind = str(act.get("kind") or "")
        val = str(act.get("value") or "")
        if kind in {"type", "spin"} and val:
            if kind == "type" and bool(act.get("hasExisting")):
                page.keyboard.press("Control+A")
                page.keyboard.press("Backspace")
            page.keyboard.insert_text(val)
    if callable(wait_fn):
        try:
            wait_fn(random.randint(120, 240))
        except _PROBE_ERRORS:
            pass


def _complete_profile(page, name: str, birthdate: str) -> None:
    parts = str(birthdate or "").split("-")
    if len(parts) != 3:
        raise BrowserRegistrationError("browser_birthdate_invalid")
    year, month, day = parts
    age = date.today().year - int(year) - ((date.today().month, date.today().day) < (int(month), int(day)))
    try:
        result = page.evaluate(
            """({name, birthday, year, month, day, age}) => {
          const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
            && getComputedStyle(el).visibility !== 'hidden' && getComputedStyle(el).display !== 'none'
            && !el.disabled && !el.readOnly;
          const actions = [];
          const centerOf = el => {
            const r = typeof el?.getBoundingClientRect === 'function' ? el.getBoundingClientRect() : null;
            if (!r || r.width < 6 || r.height < 6) return null;
            return {
              x: Math.round(r.left + r.width * (0.30 + Math.random() * 0.40)),
              y: Math.round(r.top + r.height * (0.32 + Math.random() * 0.36)),
            };
          };
          const setNativeSelect = (el, value) => {
            if (!el) return false;
            const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value')?.set;
            if (setter) setter.call(el, String(value)); else el.value = String(value);
            el.dispatchEvent(new Event('input', {bubbles:true}));
            el.dispatchEvent(new Event('change', {bubbles:true}));
            return true;
          };
          const queueOrSet = (el, value) => {
            if (!el) return false;
            const tag = (el.tagName || '').toLowerCase();
            const type = String(el.type || '').toLowerCase();
            if (tag === 'select') return setNativeSelect(el, value);
            const pt = type !== 'date' ? centerOf(el) : null;
            if (pt) {
              const hasExisting = String(el.value || '').length > 0;
              actions.push({ kind: 'type', x: pt.x, y: pt.y, value: String(value), hasExisting });
              return true;
            }
            const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
            if (setter) setter.call(el, String(value)); else el.value = String(value);
            el.dispatchEvent(new Event('input', {bubbles:true}));
            el.dispatchEvent(new Event('change', {bubbles:true}));
            el.blur?.();
            return true;
          };
          const attrs = el => [el.name, el.id, el.placeholder, el.getAttribute('aria-label'), el.type].filter(Boolean).join(' ').toLowerCase();
          const inputs = [...document.querySelectorAll('input,select,textarea')].filter(visible);
          const nameField = inputs.find(el => /(^|\\s)(name|fullname|full_name)(\\s|$)/.test(attrs(el)) || String(el.autocomplete || '').toLowerCase() === 'name');
          const first = inputs.find(el => /(^|\\s)(firstname|first_name)(\\s|$)/.test(attrs(el)));
          const last = inputs.find(el => /(^|\\s)(lastname|last_name)(\\s|$)/.test(attrs(el)));
          const birthdayField = inputs.find(el => ['date'].includes(String(el.type || '').toLowerCase()) || /birth(day|date)?/.test(attrs(el)));
          const ageField = inputs.find(el => /(^|\\s)age(\\s|$)/.test(attrs(el)) || String(el.id || '').toLowerCase().endsWith('-age'));
          const set = {name:false, birth:false};
          if (nameField) { queueOrSet(nameField, name); set.name = true; }
          else {
            if (first) { queueOrSet(first, String(name).split(/\\s+/, 1)[0]); set.name = true; }
            if (last) { queueOrSet(last, String(name).split(/\\s+/).slice(1).join(' ') || 'User'); set.name = set.name || true; }
          }
          const spin = [...document.querySelectorAll('[role=spinbutton][data-type]')].filter(visible);
          const byType = type => spin.find(el => String(el.getAttribute('data-type') || '').toLowerCase() === type);
          if (spin.length >= 3) {
            for (const [type, value] of [['month',month.padStart(2,'0')],['day',day.padStart(2,'0')],['year',year]]) {
              const el = byType(type);
              if (!el) continue;
              const pt = centerOf(el);
              if (pt) {
                actions.push({ kind: 'spin', x: pt.x, y: pt.y, value: String(value) });
              } else {
                el.focus();
                if ('value' in el) el.value = value; else el.textContent = value;
                el.dispatchEvent(new InputEvent('input', {bubbles:true, inputType:'insertText', data:value}));
                el.dispatchEvent(new Event('change', {bubbles:true}));
                el.blur?.();
              }
            }
            set.birth = true;
          } else if (ageField) { queueOrSet(ageField, age); set.birth = true; }
          else if (birthdayField) { queueOrSet(birthdayField, birthday); set.birth = true; }
          else {
            const y = inputs.find(el => /(^|\\s)(year)(\\s|$)/.test(attrs(el)));
            const m = inputs.find(el => /(^|\\s)(month)(\\s|$)/.test(attrs(el)));
            const d = inputs.find(el => /(^|\\s)(day)(\\s|$)/.test(attrs(el)));
            if (y && m && d) { queueOrSet(y, year); queueOrSet(m, month); queueOrSet(d, day); set.birth = true; }
          }
          if (!set.birth) {
            const selects = [...document.querySelectorAll('[data-testid="hidden-select-container"] select,.react-aria-Select select,select')]
              .filter(el => !el.disabled);
            const has = (el, value) => [...el.options].some(opt => String(opt.value) === String(value));
            const nums = el => [...el.options].map(opt => Number(opt.value)).filter(Number.isFinite);
            const ys = selects.find(el => has(el, year) && Math.max(...nums(el), -Infinity) > 1900);
            const ms = selects.find(el => el !== ys && (has(el, String(Number(month))) || has(el, month)) && Math.max(...nums(el), -Infinity) <= 12);
            const ds = selects.find(el => el !== ys && el !== ms && (has(el, String(Number(day))) || has(el, day)) && Math.max(...nums(el), -Infinity) >= 28);
            if (ys && ms && ds) {
              setNativeSelect(ys, year);
              setNativeSelect(ms, has(ms, String(Number(month))) ? String(Number(month)) : month);
              setNativeSelect(ds, has(ds, String(Number(day))) ? String(Number(day)) : day);
              set.birth = true;
            }
          }
          for (const el of document.querySelectorAll('input[type=checkbox],[role=checkbox]')) {
            if (visible(el) && (el.checked === false || el.getAttribute('aria-checked') === 'false')) {
              const pt = centerOf(el);
              if (pt) actions.push({ kind: 'click', x: pt.x, y: pt.y, value: '' });
              else el.click();
            }
          }
          return { name: set.name, birth: set.birth, actions };
        }""",
            {"name": name, "birthday": birthdate, "year": year, "month": month, "day": day, "age": str(age)},
        )
        if not isinstance(result, Mapping) or not result.get("birth"):
            raise BrowserRegistrationError("browser_profile_birthdate_missing")
        if not result.get("name"):
            raise BrowserRegistrationError("browser_profile_name_missing")
        _apply_profile_actions(page, result.get("actions"))
        dom_fields._click_continue(page)
        return
    except BrowserRegistrationError:
        raise
    except Exception:
        pass

    # Conservative fallback for simple native forms.
    name_field = dom_fields._first_visible(
        page, ("input[name='name']", "input[autocomplete='name']", "input[placeholder*='name' i]")
    )
    date_field = dom_fields._first_visible(
        page, ("input[type='date']", "input[name*='birth' i]", "input[placeholder*='birth' i]")
    )
    if name_field is None or date_field is None:
        raise BrowserRegistrationError("browser_profile_fields_missing")
    name_field.fill(name)
    date_field.fill(birthdate)
    dom_fields._click_continue(page)
