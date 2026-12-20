"""Fake-Playwright tests for the browser CAPTCHA solvers (2026-12-20 deep scan D1).

Covers the three Playwright-driven entry points of
``sms_tool/browser/captcha_solver.py`` that the existing behaviour tests stub
out: ``_solve_hcaptcha`` (real local bridge server + fake page), ``_solve_recaptcha``
and ``solve_recaptcha_on_page``.  No browser is launched and no external host is
contacted (the hCaptcha bridge only talks to its own 127.0.0.1 listener).
"""

from __future__ import annotations

import json
import sys
import types
import urllib.request
from typing import Any

import pytest

from sms_tool.browser import captcha_solver as cs
from sms_tool.browser.captcha_solver import (
    CaptchaError,
    _solve_hcaptcha,
    _solve_recaptcha,
    solve_recaptcha_on_page,
)


# ───────────────────────────── fake Playwright ─────────────────────────────


class FakeFrame:
    def __init__(self, url: str, *, checkbox: Any = None, selector_raises: bool = False):
        self.url = url
        self._checkbox = checkbox
        self._selector_raises = selector_raises
        self.clicked: list[Any] = []

    def wait_for_selector(self, selector: str, timeout: int = 0):
        if self._selector_raises:
            raise RuntimeError("selector not ready")
        return self._checkbox


class FakeCheckbox:
    def __init__(self):
        self.clicks = 0

    def click(self):
        self.clicks += 1


class FakePage:
    def __init__(
        self,
        *,
        url: str = "https://www.paypal.com/checkout",
        statuses: list[str] | None = None,
        tokens: list[str] | None = None,
        frames: list[FakeFrame] | None = None,
        goto_hook=None,
        title: str = "PayPal",
    ):
        self.url = url
        self._statuses = list(statuses if statuses is not None else ["solved"])
        self._tokens = list(tokens if tokens is not None else ["tok-123"])
        self.frames = frames or []
        self._goto_hook = goto_hook
        self.title_value = title
        self.screenshot_calls: list[str] = []
        self.closed = False
        self.goto_urls: list[str] = []

    def goto(self, url: str, **kwargs: Any):
        self.goto_urls.append(url)
        self.url = url
        if self._goto_hook is not None:
            self._goto_hook(url)
        return None

    def set_content(self, html: str, **kwargs: Any):
        return None

    def evaluate(self, script: str):
        if "status" in script:
            return self._statuses.pop(0) if len(self._statuses) > 1 else self._statuses[0]
        return self._tokens.pop(0) if len(self._tokens) > 1 else self._tokens[0]

    def screenshot(self, path: str):
        self.screenshot_calls.append(path)

    def title(self):
        return self.title_value

    def close(self):
        self.closed = True


class FakeContext:
    def __init__(self, page: FakePage, *, add_cookies_raises_for: str = ""):
        self._page = page
        self.cookies: list[dict[str, str]] = []
        self._raises_for = add_cookies_raises_for
        self.closed = False

    def new_page(self):
        return self._page

    def add_cookies(self, entries):
        for entry in entries:
            if self._raises_for and entry.get("name") == self._raises_for:
                raise RuntimeError("cookie rejected")
            self.cookies.append(entry)

    def close(self):
        self.closed = True


class FakeBrowser:
    def __init__(self, context: FakeContext, recorder: dict[str, Any]):
        self._context = context
        self._recorder = recorder
        self.closed = False
        self.launch_kwargs: dict[str, Any] = {}

    def new_context(self, **kwargs):
        self._recorder["context_kwargs"] = kwargs
        return self._context

    def close(self):
        if self._recorder.get("raise_on_close"):
            raise RuntimeError("close failed")
        self.closed = True


class FakePlaywrightCtx:
    def __init__(self, browser: FakeBrowser, recorder: dict[str, Any]):
        self._browser = browser
        self._recorder = recorder
        self.closed = False
        self.chromium = types.SimpleNamespace(launch=self._launch)

    def _launch(self, **kwargs):
        self._browser.launch_kwargs = kwargs
        return self._browser

    def stop(self):
        if self._recorder.get("raise_on_stop"):
            raise RuntimeError("stop failed")
        self.closed = True


@pytest.fixture
def fake_playwright(monkeypatch):
    def install(page: FakePage, *, context: FakeContext | None = None, recorder: dict[str, Any] | None = None):
        recorder = recorder if recorder is not None else {}
        ctx = context or FakeContext(page)
        browser = FakeBrowser(ctx, recorder)
        pw_ctx = FakePlaywrightCtx(browser, recorder)
        fake_module = types.SimpleNamespace(sync_playwright=lambda: types.SimpleNamespace(start=lambda: pw_ctx))
        monkeypatch.setitem(sys.modules, "playwright.sync_api", fake_module)
        return types.SimpleNamespace(page=page, context=ctx, browser=browser, pw=pw_ctx, recorder=recorder)

    return install


def _missing_playwright(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)


def _clock(monkeypatch):
    """Monotonic-ish fake clock: each ``time.time()`` advances by 1s."""
    state = {"t": 1000.0}

    def _time():
        state["t"] += 1.0
        return state["t"]

    monkeypatch.setattr(cs.time, "time", _time)
    monkeypatch.setattr(cs.time, "sleep", lambda _s: None)
    return state


def _post_result(origin: str, path: str, payload: dict[str, Any]) -> None:
    req = urllib.request.Request(
        f"{origin}{path}",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        resp.read()


# ───────────────────────────── _solve_hcaptcha ─────────────────────────────


def test_hcaptcha_missing_playwright_raises(monkeypatch):
    _missing_playwright(monkeypatch)
    with pytest.raises(CaptchaError, match="playwright is required"):
        _solve_hcaptcha(site_key="k", timeout_ms=0)


def test_hcaptcha_solves_through_the_bridge(fake_playwright):
    seen: dict[str, Any] = {}
    logs: list[str] = []

    def hook(origin_url: str):
        # The bridge server is a real loopback listener; tell it the token.
        origin = origin_url.rsplit("/index.html", 1)[0]
        _post_result(origin, "/event", {"type": "invisible_initialize", "tag": ""})
        _post_result(origin, "/event", {"type": "frame_ready", "tag": "fraud-signals"})
        _post_result(origin, "/result", {"response": "hc-token", "ekey": "hc-ekey"})

    page = FakePage(goto_hook=hook)
    env = fake_playwright(page)
    token, ekey = _solve_hcaptcha(
        site_key="hc-key", rqdata="rq", proxy="http://u:p@h:1", timeout_ms=5000, log=logs.append
    )
    assert (token, ekey) == ("hc-token", "hc-ekey")
    assert page.goto_urls and page.goto_urls[0].endswith("/index.html")
    assert env.browser.launch_kwargs["headless"] is True
    assert env.browser.launch_kwargs["proxy"]["server"] == "http://h:1"
    assert env.recorder["context_kwargs"]["locale"] == "en-US"
    assert env.context.closed is False  # context stays owned by browser.close in this solver
    assert env.browser.closed is True and env.pw.closed is True and page.closed is True
    assert any("site_key=hc-key" in line for line in logs)


def test_hcaptcha_empty_token_raises(fake_playwright):
    def hook(origin_url: str):
        origin = origin_url.rsplit("/index.html", 1)[0]
        _post_result(origin, "/result", {"response": "", "ekey": ""})

    env = fake_playwright(FakePage(goto_hook=hook))
    with pytest.raises(CaptchaError, match="empty token"):
        _solve_hcaptcha(site_key="hc-key", timeout_ms=5000)
    assert env.browser.closed is True


def test_hcaptcha_bridge_error_raises(fake_playwright):
    def hook(origin_url: str):
        origin = origin_url.rsplit("/index.html", 1)[0]
        _post_result(origin, "/error", {"error": "invisible_failed"})

    env = fake_playwright(FakePage(goto_hook=hook))
    with pytest.raises(CaptchaError, match="hCaptcha error"):
        _solve_hcaptcha(site_key="hc-key", timeout_ms=5000)
    assert env.browser.closed is True


def test_hcaptcha_timeout_raises(fake_playwright):
    env = fake_playwright(FakePage())
    with pytest.raises(CaptchaError, match="hCaptcha timeout"):
        _solve_hcaptcha(site_key="hc-key", timeout_ms=0)
    assert env.page.closed is True


def test_hcaptcha_cleanup_errors_are_swallowed(fake_playwright):
    def hook(origin_url: str):
        origin = origin_url.rsplit("/index.html", 1)[0]
        _post_result(origin, "/result", {"response": "t", "ekey": ""})

    env = fake_playwright(FakePage(goto_hook=hook), recorder={"raise_on_close": True, "raise_on_stop": True})
    assert _solve_hcaptcha(site_key="hc-key", timeout_ms=5000) == ("t", "")


# ───────────────────────────── _solve_recaptcha ────────────────────────────


def test_recaptcha_missing_playwright_raises(monkeypatch):
    _missing_playwright(monkeypatch)
    with pytest.raises(CaptchaError, match="playwright is required for reCAPTCHA"):
        _solve_recaptcha(site_key="rc-key", timeout_ms=0)


def test_recaptcha_solves_when_status_becomes_solved(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    page = FakePage(statuses=["loading", "solved"], tokens=["rc-token"])
    env = fake_playwright(page)
    logs: list[str] = []
    token, ekey = _solve_recaptcha(site_key="rc-key", timeout_ms=10_000, log=logs.append)
    assert (token, ekey) == ("rc-token", "")
    assert env.recorder["context_kwargs"]["locale"] == "en-US"
    assert env.browser.closed is True and env.pw.closed is True
    assert any("reCAPTCHA solved" in line for line in logs)


def test_recaptcha_error_status_raises(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    page = FakePage(statuses=["error: bad"], tokens=[""])
    fake_playwright(page)
    with pytest.raises(CaptchaError, match="reCAPTCHA error"):
        _solve_recaptcha(site_key="rc-key", timeout_ms=10_000)


def test_recaptcha_solved_without_token_raises(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    page = FakePage(statuses=["solved"], tokens=[""])
    fake_playwright(page)
    with pytest.raises(CaptchaError, match="empty token"):
        _solve_recaptcha(site_key="rc-key", timeout_ms=10_000)


def test_recaptcha_timeout_raises(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    page = FakePage(statuses=["loading"], tokens=[""])
    fake_playwright(page)
    with pytest.raises(CaptchaError, match="reCAPTCHA timeout"):
        _solve_recaptcha(site_key="rc-key", timeout_ms=0)


# ─────────────────────────── solve_recaptcha_on_page ──────────────────────────


def test_on_page_missing_playwright_raises(monkeypatch):
    _missing_playwright(monkeypatch)
    with pytest.raises(CaptchaError, match="playwright is required"):
        solve_recaptcha_on_page(page_url="https://www.paypal.com/checkout")


def test_on_page_v3_token_without_iframe(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    page = FakePage(tokens=["v3-token"])
    env = fake_playwright(page)
    logs: list[str] = []
    token, ekey = solve_recaptcha_on_page(
        page_url="https://www.paypal.com/checkout",
        cookies={"s": "1"},
        timeout_ms=10_000,
        log=logs.append,
    )
    assert (token, ekey) == ("v3-token", "")
    assert page.goto_urls == ["https://www.paypal.com/checkout"]
    assert env.browser.closed is True and env.context.closed is True and page.closed is True
    assert any("v3 token extracted" in line for line in logs)


def test_on_page_iframe_click_then_token(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    checkbox = FakeCheckbox()
    frame = FakeFrame("https://www.google.com/recaptcha/api2/anchor", checkbox=checkbox)
    page = FakePage(frames=[frame], tokens=["", "solved-token"])
    fake_playwright(page)
    logs: list[str] = []
    token, ekey = solve_recaptcha_on_page(page_url="https://www.paypal.com/x", timeout_ms=10_000, log=logs.append)
    assert token == "solved-token"
    assert checkbox.clicks == 1
    assert any("iframe found" in line for line in logs)


def test_on_page_checkbox_click_failure_is_logged_and_continues(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    frame = FakeFrame("https://www.google.com/recaptcha/api2/anchor", selector_raises=True)
    page = FakePage(frames=[frame], tokens=["tok-after-failure"])
    fake_playwright(page)
    logs: list[str] = []
    token, _ = solve_recaptcha_on_page(page_url="https://www.paypal.com/x", timeout_ms=10_000, log=logs.append)
    assert token == "tok-after-failure"
    assert any("checkbox click failed" in line for line in logs)


def test_on_page_image_challenge_branch(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    anchor = FakeFrame("https://www.google.com/recaptcha/api2/anchor", checkbox=FakeCheckbox())
    challenge = FakeFrame("https://www.google.com/recaptcha/api2/bframe")
    page = FakePage(frames=[anchor, challenge], tokens=["", "after-challenge"])
    fake_playwright(page)
    logs: list[str] = []
    token, _ = solve_recaptcha_on_page(page_url="https://www.paypal.com/x", timeout_ms=10_000, log=logs.append)
    assert token == "after-challenge"
    assert any("Image challenge detected" in line for line in logs)
    assert any("captcha_challenge.png" in p for p in page.screenshot_calls)


def test_on_page_no_iframe_no_token_raises_with_debug_screenshot(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    page = FakePage(tokens=[""])
    fake_playwright(page)
    logs: list[str] = []
    with pytest.raises(CaptchaError, match="iframe not found"):
        solve_recaptcha_on_page(page_url="https://www.paypal.com/x", timeout_ms=10_000, log=logs.append)
    assert any("captcha_debug.png" in p for p in page.screenshot_calls)
    assert any("page title: PayPal" in line for line in logs)


def test_on_page_timeout_raises(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    anchor = FakeFrame("https://www.google.com/recaptcha/api2/anchor", checkbox=FakeCheckbox())
    page = FakePage(frames=[anchor], tokens=[""])
    fake_playwright(page)
    with pytest.raises(CaptchaError, match="solve timeout"):
        solve_recaptcha_on_page(page_url="https://www.paypal.com/x", timeout_ms=10_000)


def test_on_page_invalid_cookie_is_skipped(fake_playwright, monkeypatch):
    _clock(monkeypatch)
    page = FakePage(tokens=["tok"])
    env = fake_playwright(page, context=FakeContext(page, add_cookies_raises_for="bad"))
    token, _ = solve_recaptcha_on_page(
        page_url="https://www.paypal.com/x",
        cookies={"good": "1", "bad": "2", "": "skip"},
        timeout_ms=10_000,
    )
    assert token == "tok"
    assert [c["name"] for c in env.context.cookies] == ["good"]
