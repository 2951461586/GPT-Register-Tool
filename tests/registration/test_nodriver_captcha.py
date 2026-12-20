"""Fake-driver tests for ``browser/nodriver_captcha.py`` (2026-12-20 deep scan D1).

The nodriver PayPal CAPTCHA fallback sat at 8.5% coverage because every branch
was a live undetected-Chrome interaction.  The browser and page are faked here
(async methods returning canned content/cookies) and ``asyncio.sleep`` is
stubbed so nothing waits or dials out.
"""

from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import patch

from sms_tool.browser import nodriver_captcha as nc


def _run(coro):
    return asyncio.run(coro)


async def _no_sleep(_seconds):
    return None


class FakeCookie:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class FakeElement:
    def __init__(self):
        self.clicked = 0

    async def click(self):
        self.clicked += 1


class FakeFrame:
    def __init__(self, url, *, select_result=None, js_result="clicked"):
        self.url = url
        self._select_result = select_result
        self._js_result = js_result
        self.select_calls = 0
        self.evaluate_calls = 0

    async def select(self, selector, timeout=10):
        self.select_calls += 1
        if self._select_result is None:
            raise RuntimeError("no checkbox")
        return self._select_result

    async def evaluate(self, script):
        self.evaluate_calls += 1
        return self._js_result


class FakePage:
    def __init__(self, *, contents=None, frames=None, verify_error=None, select_result=None, title="PayPal"):
        self._contents = list(contents or ["paypal checkout"])
        self.url = "https://www.paypal.com/checkout"
        self.title = title
        self.frames = frames or []
        self.verify_error = verify_error
        self.verify_calls = 0
        self.select_result = select_result
        self.selected: list[str] = []

    async def get_content(self):
        if len(self._contents) > 1:
            return self._contents.pop(0)
        return self._contents[0]

    async def evaluate(self, script):
        return self.title

    async def get_frames(self):
        return self.frames

    async def verify_cf(self):
        self.verify_calls += 1
        if self.verify_error is not None:
            raise self.verify_error

    async def select(self, selector, timeout=3):
        self.selected.append(selector)
        return self.select_result


class FakeCookieJar:
    def __init__(self, cookies=None, error=None):
        self._cookies = cookies if cookies is not None else []
        self._error = error

    async def get_all(self):
        if self._error is not None:
            raise self._error
        return self._cookies


class FakeBrowser:
    def __init__(self, page, *, cookies=None, cookie_error=None):
        self.page = page
        self.cookies = FakeCookieJar(cookies, cookie_error)
        self.stopped = False
        self.get_urls: list[str] = []

    async def get(self, url):
        self.get_urls.append(url)
        return self.page

    def stop(self):
        self.stopped = True


def test_missing_nodriver_module_reports_it_loudly(monkeypatch):
    monkeypatch.setitem(sys.modules, "nodriver", None)
    result = nc.solve_captcha_with_nodriver("https://www.paypal.com/checkout")
    assert result["ok"] is False
    assert "nodriver not installed" in result["error"]


def test_solve_captcha_with_nodriver_delegates_to_async_loop(monkeypatch):
    calls = {}

    class FakeLoop:
        def run_until_complete(self, coro):
            calls["ran"] = True
            coro.close()
            return {"ok": True}

    fake_uc = types.SimpleNamespace(loop=lambda: FakeLoop())
    monkeypatch.setitem(sys.modules, "nodriver", fake_uc)
    result = nc.solve_captcha_with_nodriver("https://www.paypal.com/x", proxy="http://p:1", headless=True, timeout=5)
    assert result == {"ok": True}
    assert calls["ran"] is True


def test_do_solve_happy_path_extracts_cookies():
    page = FakePage(contents=["paypal sign in"], title="PayPal Checkout")
    browser = FakeBrowser(page, cookies=[FakeCookie("_session", "abc"), FakeCookie("x", "y")])
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        result = _run(nc._do_solve(browser, "https://www.paypal.com/checkout", timeout=30))
    assert result["ok"] is True
    assert result["cookies"] == {"_session": "abc", "x": "y"}
    assert result["cookie_header"] == "_session=abc; x=y"
    assert result["final_title"] == "PayPal Checkout"
    assert result["captcha_found"] is False
    assert browser.get_urls == ["https://www.paypal.com/checkout"]


def test_do_solve_cloudflare_challenge_calls_verify_cf():
    page = FakePage(contents=["just a moment... cloudflare challenge", "paypal home"], title="Home")
    browser = FakeBrowser(page, cookies=[FakeCookie("s", "1")])
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        result = _run(nc._do_solve(browser, "https://www.paypal.com/", timeout=30))
    assert page.verify_calls == 1
    assert result["ok"] is True


def test_do_solve_verify_cf_failure_is_swallowed():
    page = FakePage(
        contents=["cloudflare challenge", "paypal home"],
        title="Home",
        verify_error=RuntimeError("captcha plugin unavailable"),
    )
    browser = FakeBrowser(page, cookies=[FakeCookie("s", "1")])
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        result = _run(nc._do_solve(browser, "https://www.paypal.com/", timeout=30))
    assert page.verify_calls == 1
    assert result["ok"] is True


def test_do_solve_recaptcha_page_runs_solver():
    page = FakePage(contents=["recaptcha widget"], title="Verify", verify_error=None)
    browser = FakeBrowser(page, cookies=[FakeCookie("s", "1")])
    # Frames: no recaptcha; verify_cf succeeds -> solved.
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        result = _run(nc._do_solve(browser, "https://www.paypal.com/checkout", timeout=30))
    assert result["captcha_found"] is True
    assert page.verify_calls == 1
    assert result["ok"] is True


def test_do_solve_no_cookies_is_not_ok():
    page = FakePage(contents=["paypal"], title="PayPal")
    browser = FakeBrowser(page, cookies=[])
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        result = _run(nc._do_solve(browser, "https://www.paypal.com/", timeout=30))
    assert result["ok"] is False
    assert result["cookies"] == {}


def test_try_solve_recaptcha_clicks_checkbox_in_frame():
    checkbox = FakeElement()
    frame = FakeFrame("https://www.google.com/recaptcha/api2/anchor", select_result=checkbox)
    page = FakePage(frames=[frame])
    browser = FakeBrowser(page)
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        solved = _run(nc._try_solve_recaptcha(page, browser, deadline=0.0))
    assert solved is True
    assert checkbox.clicked == 1


def test_try_solve_recaptcha_js_click_fallback():
    frame = FakeFrame("https://www.google.com/recaptcha/api2/anchor", select_result=None, js_result="clicked")
    page = FakePage(frames=[frame])
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        assert _run(nc._try_solve_recaptcha(page, FakeBrowser(page), deadline=0.0)) is True
    assert frame.evaluate_calls == 1


def test_try_solve_recaptcha_frame_without_recaptcha_is_skipped():
    plain = FakeFrame("https://www.paypal.com/frame", select_result=FakeElement())
    page = FakePage(frames=[plain], verify_error=None)
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        assert _run(nc._try_solve_recaptcha(page, FakeBrowser(page), deadline=0.0)) is True
    assert plain.select_calls == 0
    assert page.verify_calls == 1


def test_try_solve_recaptcha_main_page_selector_click():
    element = FakeElement()
    page = FakePage(frames=[], verify_error=RuntimeError("no verify_cf"), select_result=element)
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        assert _run(nc._try_solve_recaptcha(page, FakeBrowser(page), deadline=0.0)) is True
    assert element.clicked == 1
    assert page.selected == ["#recaptcha-anchor"]


def test_try_solve_recaptcha_returns_false_when_nothing_works():
    page = FakePage(frames=[], verify_error=RuntimeError("no verify_cf"), select_result=None)
    with patch.object(nc.asyncio, "sleep", _no_sleep):
        assert _run(nc._try_solve_recaptcha(page, FakeBrowser(page), deadline=0.0)) is False


def test_extract_cookies_accepts_tuples():
    browser = FakeBrowser(FakePage(), cookies=[("a", "1"), ("b", "2"), ("", "skip")])
    assert _run(nc._extract_cookies(browser)) == {"a": "1", "b": "2"}


def test_extract_cookies_jar_failure_degrades_to_empty_without_nodriver():
    browser = FakeBrowser(FakePage(), cookie_error=RuntimeError("jar gone"))
    # nodriver is not installed in tests -> the CDP fallback import fails and is swallowed.
    assert _run(nc._extract_cookies(browser)) == {}
