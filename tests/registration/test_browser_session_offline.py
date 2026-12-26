"""Offline tests for ``sms_tool.registration_drivers.browser_session``.

Contexts, pages, browsers and Playwright's request API are replaced with plain
Python fakes; no browser binary and no network are touched.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

from sms_tool.registration_drivers import browser_session as bs


class _FakePage:
    def __init__(self, url="https://chatgpt.com/", *, closed=False, raise_on_front=False) -> None:
        self.url = url
        self._closed = closed
        self._raise_on_front = raise_on_front
        self.goto_calls = []
        self.evaluate_calls = []
        self.evaluate_result = {"status": 200, "body": {"accessToken": "at"}}
        self.raise_on_goto = False

    def is_closed(self):
        return self._closed

    def bring_to_front(self):
        if self._raise_on_front:
            raise RuntimeError("front failed")

    def goto(self, url, **kw):
        self.goto_calls.append(url)
        if self.raise_on_goto:
            raise RuntimeError("goto failed")

    def evaluate(self, js, *args):
        self.evaluate_calls.append((js, args))
        return self.evaluate_result


class _FakeRequestContext:
    def __init__(self, responses):
        self._responses = list(responses)
        self.urls = []

    def get(self, url, timeout=None):
        self.urls.append(url)
        item = self._responses.pop(0) if self._responses else None
        if isinstance(item, Exception):
            raise item
        return item


class _FakeContext:
    def __init__(self, pages=None, cookies=None, request=None):
        self.pages = list(pages or [])
        self._cookies = list(cookies or [])
        self.request = request
        self.closed = False
        self.added_cookies = []
        self.new_page_calls = 0

    def set_default_timeout(self, ms):
        self.timeout_ms = ms

    def new_page(self):
        self.new_page_calls += 1
        p = _FakePage()
        self.pages.append(p)
        return p

    def cookies(self):
        return self._cookies

    def add_cookies(self, cookies):
        self.added_cookies.append(cookies)

    def close(self):
        self.closed = True


def _session(**kw) -> bs.PlaywrightBrowserSession:
    s = bs.PlaywrightBrowserSession(**kw)
    return s


def test_init_defaults_and_proxy() -> None:
    s = _session(timeout_ms=100, viewport=(0, 0))
    assert s.timeout_ms == 5000 and s.viewport["width"] > 0
    assert bs._playwright_proxy(None) is None
    proxy = bs._playwright_proxy("socks5h://u:p@1.2.3.4:1080")
    assert proxy is not None and proxy["server"].startswith("socks5://")


def test_cookies_and_release_and_renew_context() -> None:
    s = _session()
    assert s.cookie_header() == "" and s.cookies() == []
    ctx = _FakeContext(cookies=[{"name": "a", "value": "1"}, {"name": "", "value": "2"}])
    s.context = ctx
    assert s.cookie_header() == "a=1" and s.cookies() == ctx.cookies()

    # renew requires resident browser + playwright
    with pytest.raises(RuntimeError, match="browser_not_resident"):
        s.renew_account_context()

    new_ctx = _FakeContext()
    s.browser = SimpleNamespace(new_context=lambda **kw: new_ctx)
    cast(Any, s)._playwright = SimpleNamespace(stop=lambda: None)
    out = s.renew_account_context(locale="fr-FR", timezone_id="Europe/Paris", viewport=(1280, 720))
    assert out is s and ctx.closed is True and s.context is new_ctx
    assert s.stealth_status.get("playwright_stealth") is False or isinstance(s.stealth_status, dict)


def test_close_releases_everything_and_calls_proxy_closer() -> None:
    closed = {"ctx": 0, "br": 0, "pw": 0, "proxy": 0}
    s = _session()

    class Ctx:
        def close(self):
            closed["ctx"] += 1

    class Br:
        def close(self):
            closed["br"] += 1

    class Pw:
        def stop(self):
            closed["pw"] += 1

    handle = SimpleNamespace(summary_line=lambda: "summary", snapshot=lambda: {"bytes": 10})
    cast(Any, s)._data_saver_handle = handle
    assert s.data_saver_snapshot() == {"bytes": 10}
    cast(Any, s).context, s.browser, s._playwright = Ctx(), Br(), cast(Any, Pw())
    s._proxy_closer = lambda: closed.__setitem__("proxy", closed["proxy"] + 1)
    s.close()
    assert closed == {"ctx": 1, "br": 1, "pw": 1, "proxy": 1}
    assert s.context is None and s.browser is None and s._playwright is None
    assert s.data_saver_snapshot() is None


def test_page_scoring_selection_and_switching() -> None:
    s = _session()
    fallback = _FakePage("https://example.com/")
    s.page = fallback
    s.context = _FakeContext([])
    assert s.select_live_page() is fallback

    otp_page = _FakePage("https://chatgpt.com/email-verification?x=1", raise_on_front=True)
    chat = _FakePage("https://chatgpt.com/auth/login")
    auth = _FakePage("https://auth.openai.com/login")
    closed_page = _FakePage("https://chatgpt.com/otp", closed=True)
    s.context = _FakeContext([chat, otp_page, auth, closed_page])
    assert s.select_live_page() is otp_page  # highest score 100, bring_to_front error ignored

    # switch_to_chatgpt_page skips closed pages and non-chatgpt urls
    s2 = _session()
    good_chat = _FakePage("https://chatgpt.com/c/123")
    s2.context = _FakeContext(
        [_FakePage("https://example.com"), _FakePage("https://chatgpt.com", closed=True), good_chat]
    )
    assert s2.switch_to_chatgpt_page() is True and s2.page is good_chat

    # _page_is_open handles non-bool is_closed and raising is_closed
    assert bs.PlaywrightBrowserSession._page_is_open(SimpleNamespace(is_closed=lambda: "x")) is True
    assert (
        bs.PlaywrightBrowserSession._page_is_open(
            SimpleNamespace(is_closed=lambda: (_ for _ in ()).throw(RuntimeError()))
        )
        is False
    )
    assert bs.PlaywrightBrowserSession._is_chatgpt_url("https://sub.chatgpt.com/a") is True
    assert bs.PlaywrightBrowserSession._is_chatgpt_url("https://evilchatgpt.com") is False


def test_ensure_chatgpt_context(monkeypatch) -> None:
    s = _session()
    assert s.ensure_chatgpt_context() is False  # no page

    p = _FakePage("https://chatgpt.com")
    s.page = p
    assert s.ensure_chatgpt_context(auto_jump_wait=0) is True

    # page not on chatgpt, no other chatgpt page -> navigates to chatgpt origin
    p2 = _FakePage("https://example.com")
    p2.raise_on_goto = True

    class NavPage(_FakePage):
        def goto(self, url, **kw):
            super().goto(url, **kw)
            self.url = url

    nav = NavPage("https://example.com")
    s.page = nav
    monkeypatch.setattr(s, "switch_to_chatgpt_page", lambda: False)
    monkeypatch.setattr(bs.time, "sleep", lambda s: None)
    assert s.ensure_chatgpt_context(auto_jump_wait=0) is True and nav.goto_calls


def test_add_device_cookie_and_fetch_json(monkeypatch) -> None:
    s = _session()
    s.add_device_cookie("", "https://chatgpt.com", "https://auth.openai.com")
    s.context = _FakeContext()
    s.add_device_cookie("did-1", "https://chatgpt.com/", "https://auth.openai.com/")
    assert len(s.context.added_cookies[0]) == 2
    cookies = s.context.added_cookies[0]
    assert any(c.get("url") == "https://chatgpt.com/" for c in cookies)
    openai_cookie = [c for c in cookies if c.get("name") == "oai-did" and c.get("domain") == ".openai.com"]
    assert len(openai_cookie) == 1
    s.add_device_cookie("did-1", "not-a-url", "")

    # fetch_json without page raises
    s2 = _session()
    with pytest.raises(RuntimeError, match="browser_session_not_started"):
        s2.fetch_json("https://chatgpt.com/api/auth/session")

    # fetch_json fast path via request context returns 200 with accessToken
    resp = SimpleNamespace(status=200, text=lambda: '{"accessToken":"at"}', json=lambda: {"accessToken": "at"})
    req = _FakeRequestContext([resp])
    s3 = _session()
    s3.page = _FakePage("https://chatgpt.com/")
    s3.context = _FakeContext(pages=[s3.page], request=req)
    out = s3.fetch_json("https://chatgpt.com/api/auth/session")
    assert out["status"] == 200 and out["body"]["accessToken"] == "at"

    # request context returns 401 -> preserves diagnostic response, doesn't fall back to page fetch
    bad = SimpleNamespace(status=401, text=lambda: '{"error":"invalid"}', json=lambda: {"error": "invalid"})
    s4 = _session()
    s4.page = _FakePage("https://chatgpt.com/")
    s4.context = _FakeContext(pages=[s4.page], request=_FakeRequestContext([bad]))
    out2 = s4.fetch_json("https://chatgpt.com/api/auth/session")
    assert out2["status"] == 401

    # request context returns empty 200 without token -> page evaluate path (with ensure_chatgpt_context ok)
    empty = SimpleNamespace(status=200, text=lambda: "{}", json=lambda: {})
    s5 = _session()
    p5 = _FakePage("https://chatgpt.com/")
    p5.evaluate_result = {"status": 200, "body": {"accessToken": "from-page"}}
    s5.page = p5
    s5.context = _FakeContext(pages=[p5], request=_FakeRequestContext([empty]))
    out3 = s5.fetch_json("https://chatgpt.com/api/auth/session", headers=cast(Any, {"x-custom": "1", "skip": None}))
    assert out3["body"]["accessToken"] == "from-page"


def test_enter_missing_playwright_and_open_browser(monkeypatch, tmp_path) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(RuntimeError, match="browser_dependency_missing"):
        _session().__enter__()
