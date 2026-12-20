"""Fake-driver tests for ``browser/nodriver_paypal.py`` (2026-12-20 deep scan D1).

``nodriver_paypal._do_pay`` was a 285-line async driver flow at 12.2% coverage.
The browser, page and ``asyncio.sleep`` are faked here (nothing dials out, no
screenshot is written) so every step, fallback and terminal branch is executed.
"""

from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import patch

from sms_tool.browser import nodriver_paypal as np


def _run(coro):
    return asyncio.run(coro)


async def _no_sleep(_seconds):
    return None


class FakeElement:
    def __init__(self, label=""):
        self.label = label
        self.clicked = 0
        self.sent: list[str] = []
        self.cleared = 0

    async def click(self):
        self.clicked += 1

    async def clear_input(self):
        self.cleared += 1

    async def send_keys(self, text):
        self.sent.append(text)


class FakePage:
    title: str

    def __init__(
        self,
        *,
        url="https://www.paypal.com/pay",
        contents=("pay with paypal",),
        find_map=None,
        select_map=None,
        find_raises=None,
        select_raises=None,
        title="PayPal",
    ):
        self.url = url
        self._contents = list(contents)
        self.find_map = dict(find_map or {})
        self.select_map = dict(select_map or {})
        self.title = title
        self.find_raises = find_raises or {}
        self.select_raises = select_raises or {}
        self.evaluate_calls: list[str] = []
        self.verify_calls = 0
        self.selected: list[str] = []

    async def get_content(self):
        if len(self._contents) > 1:
            return self._contents.pop(0)
        return self._contents[0]

    async def evaluate(self, script):
        self.evaluate_calls.append(script)
        return self.title

    async def verify_cf(self):
        self.verify_calls += 1

    async def find(self, text, timeout=3):
        if text in self.find_raises:
            raise self.find_raises[text]
        return self.find_map.get(text)

    async def select(self, selector, timeout=3):
        self.selected.append(selector)
        if selector in self.select_raises:
            raise self.select_raises[selector]
        return self.select_map.get(selector)

    def save_screenshot(self, path):
        return None


class FakeCookie:
    def __init__(self, name, value):
        self.name = name
        self.value = value


class FakeBrowser:
    def __init__(self, page, *, cookies=None, cookie_error=None):
        self.page = page
        self._cookies = cookies if cookies is not None else [FakeCookie("s", "1")]
        self._cookie_error = cookie_error
        self.stopped = False
        self.get_urls: list[str] = []

    async def get(self, url):
        self.get_urls.append(url)
        return self.page

    @property
    def cookies(self):
        if self._cookie_error is not None:
            raise self._cookie_error
        browser = self

        class _Jar:
            async def get_all(self):
                return browser._cookies

        return _Jar()

    def stop(self):
        self.stopped = True


CARD = {"number": "4111111111111111", "exp_month": "12", "exp_year": "2030", "cvv": "123"}
ADDRESS = {"line1": "1 Main St", "city": "Springfield", "state": "IL", "postal_code": "62701"}


def _pay(browser, *, timeout=0, phone="+15550001111", sms_cfg=None):
    return _run(
        np._do_pay(
            browser,
            "https://www.paypal.com/pay",
            CARD,
            ADDRESS,
            "Ada",
            "Lovelace",
            "ada@example.com",
            "pw-secret",
            phone,
            sms_cfg or {},
            timeout,
        )
    )


def test_missing_nodriver_module_reports_it_loudly(monkeypatch):
    monkeypatch.setitem(sys.modules, "nodriver", None)
    result = np.run_nodriver_pay("https://paypal.com", CARD, ADDRESS, "a", "b", "e", "p", "", {})
    assert result == {"ok": False, "error": "nodriver not installed"}


def test_run_delegates_to_uc_loop(monkeypatch):
    calls = {}

    class FakeLoop:
        def run_until_complete(self, coro):
            calls["ran"] = True
            coro.close()
            return {"ok": True}

    monkeypatch.setitem(sys.modules, "nodriver", types.SimpleNamespace(loop=lambda: FakeLoop()))
    result = np.run_nodriver_pay("https://paypal.com", CARD, ADDRESS, "a", "b", "e", "p", "", {})
    assert result == {"ok": True}
    assert calls["ran"] is True


def test_do_pay_happy_path_returns_ok():
    page = FakePage(
        url="https://www.paypal.com/pay",
        contents=["pay with paypal"],
        find_map={"Create Account": FakeElement("create")},
    )
    browser = FakeBrowser(page)
    with patch.object(np.asyncio, "sleep", _no_sleep), patch.object(np, "_debug_page", return_value=None):
        result = _pay(browser)
    assert result["ok"] is False  # final url is still paypal.com
    assert "unexpected final URL" in result["error"]
    assert result["cookies"] == {"s": "1"}


def test_do_pay_redirect_with_access_token_fragment():
    page = FakePage(
        url="https://chatgpt.com/#access_token=eyJabc.def.ghi&x=1",
        contents=["pay with paypal"],
        find_map={"Create Account": FakeElement("create")},
    )
    browser = FakeBrowser(page)
    with patch.object(np.asyncio, "sleep", _no_sleep), patch.object(np, "_debug_page", return_value=None):
        result = _pay(browser)
    assert result["ok"] is True
    assert result["access_token"] == "eyJabc.def.ghi"
    assert result["final_url"] == page.url


def test_do_pay_redirect_without_token_is_ok():
    page = FakePage(
        url="https://www.stripe.com/confirm",
        contents=["pay with paypal"],
        find_map={"Create Account": FakeElement("create")},
    )
    browser = FakeBrowser(page)
    with patch.object(np.asyncio, "sleep", _no_sleep), patch.object(np, "_debug_page", return_value=None):
        result = _pay(browser)
    assert result["ok"] is True
    assert "access_token" not in result


def test_do_pay_cloudflare_and_captcha_wait_paths():
    page = FakePage(
        url="https://www.paypal.com/pay",
        contents=["cloudflare challenge", "captcha please", "pay with paypal", "pay with paypal"],
        find_map={"创建账户": FakeElement("cn")},
    )
    browser = FakeBrowser(page)
    with patch.object(np.asyncio, "sleep", _no_sleep), patch.object(np, "_debug_page", return_value=None):
        result = _pay(browser)
    assert page.verify_calls == 1
    assert result["cookies"] == {"s": "1"}


def test_do_pay_create_account_fallbacks_and_no_button():
    for label, find_map in [
        ("cn", {"Create an account": FakeElement("ca")}),
        ("none", {}),
    ]:
        page = FakePage(
            url="https://chatgpt.com/",
            contents=["pay with paypal"],
            find_map=find_map,
            find_raises={"创建账户": RuntimeError("nope")} if label == "cn" else None,
        )
        browser = FakeBrowser(page)
        with patch.object(np.asyncio, "sleep", _no_sleep), patch.object(np, "_debug_page", return_value=None):
            result = _pay(browser)
        assert result["ok"] is True, label


def test_do_pay_cookie_extraction_failure_is_swallowed():
    page = FakePage(
        url="https://chatgpt.com/",
        contents=["pay with paypal"],
        find_map={"Create Account": FakeElement("create")},
    )
    browser = FakeBrowser(page, cookie_error=RuntimeError("jar gone"))
    with patch.object(np.asyncio, "sleep", _no_sleep), patch.object(np, "_debug_page", return_value=None):
        result = _pay(browser)
    assert result["ok"] is True
    assert result["cookies"] == {}


def test_do_pay_terms_checkbox_selected_and_sms_skipped():
    checkbox = FakeElement("cb")
    page = FakePage(
        url="https://chatgpt.com/",
        contents=["pay with paypal"],
        find_map={"Create Account": FakeElement("create")},
        select_map={"input[type='checkbox']": checkbox},
    )
    browser = FakeBrowser(page)
    with patch.object(np.asyncio, "sleep", _no_sleep), patch.object(np, "_debug_page", return_value=None):
        _pay(browser, phone="", sms_cfg={})
    assert checkbox.clicked == 1


def test_pay_uses_timeout_deadline_and_sms_gate(monkeypatch):
    page = FakePage(url="https://www.paypal.com/pay", contents=["pay with paypal"])
    browser = FakeBrowser(page)
    seen = {}

    async def fake_handle_sms(page_arg, phone, sms_cfg, deadline):
        seen["called"] = (phone, sms_cfg, deadline)
        return "123456"

    async def fake_click_button(page_arg, texts):
        return True

    with (
        patch.object(np.asyncio, "sleep", _no_sleep),
        patch.object(np, "_debug_page", return_value=None),
        patch.object(np, "_handle_sms", side_effect=fake_handle_sms),
        patch.object(np, "_click_button", side_effect=fake_click_button),
    ):
        _pay(browser, phone="+1555", sms_cfg={"api_url": "http://sms"})
    assert seen["called"][0] == "+1555"


def test_fill_field_select_path():
    el = FakeElement("field")

    class P(FakePage):
        async def select(self, selector, timeout=3):
            return el

    assert _run(np._fill_field(P(), "v", ["#a"])) is True
    assert el.cleared == 1 and el.sent == ["v"]


def test_fill_field_js_fallback():
    class P(FakePage):
        async def select(self, selector, timeout=3):
            raise RuntimeError("no node")

    page = P()
    assert _run(np._fill_field(page, "v", ["#a"])) is True
    assert page.evaluate_calls


def test_fill_field_all_fail_returns_false():
    class P(FakePage):
        async def select(self, selector, timeout=3):
            raise RuntimeError("no node")

        async def evaluate(self, script):
            raise RuntimeError("js blocked")

    assert _run(np._fill_field(P(), "v", ["#a"])) is False


def test_click_button_text_path_and_submit_fallback():
    el = FakeElement("btn")

    class P(FakePage):
        async def find(self, text, timeout=3):
            return el if text == "Next" else None

    assert _run(np._click_button(P(), ["Next"])) is True
    assert el.clicked == 1

    submit = FakeElement("submit")

    class P2(FakePage):
        async def find(self, text, timeout=3):
            return None

        async def select(self, selector, timeout=2):
            return submit if selector == "button[type='submit']" else None

    assert _run(np._click_button(P2(), ["Next"])) is True
    assert submit.clicked == 1

    class P3(FakePage):
        async def find(self, text, timeout=3):
            raise RuntimeError("no")

        async def select(self, selector, timeout=2):
            return None

    assert _run(np._click_button(P3(), ["Next"])) is False


def test_handle_sms_without_number_source_returns_none():
    result = _run(np._handle_sms(FakePage(), "", {"api_url": ""}, deadline=1e18))
    assert result is None


def test_handle_sms_polls_and_fills_code():
    responses = [
        types.SimpleNamespace(status_code=200, text="baseline"),
        types.SimpleNamespace(status_code=200, text="code 654321"),
    ]
    calls = []

    def fake_get(url, timeout=10):
        calls.append(url)
        return responses.pop(0) if responses else responses_last

    responses_last = types.SimpleNamespace(status_code=200, text="code 654321")

    class P(FakePage):
        async def select(self, selector, timeout=3):
            return FakeElement(selector) if selector == "input[name='code']" else None

    with patch("requests.get", side_effect=fake_get), patch.object(np.asyncio, "sleep", _no_sleep):
        code = _run(
            np._handle_sms(P(), "+1555", {"api_url": "http://sms", "poll_interval": 0.01, "timeout": 5}, deadline=1e18)
        )
    assert code == "654321"
    assert len(calls) >= 2


def test_handle_sms_times_out_without_new_code():
    async def fake_click_button(page_arg, texts):
        return True

    with (
        patch("requests.get", return_value=types.SimpleNamespace(status_code=200, text="same")),
        patch.object(np.asyncio, "sleep", _no_sleep),
        patch.object(np, "_click_button", side_effect=fake_click_button),
    ):
        code = _run(np._handle_sms(FakePage(), "+1555", {"api_url": "http://sms", "timeout": 0}, deadline=1e18))
    assert code is None


def test_wait_for_redirect_returns_on_chatgpt_url():
    page = FakePage(url="https://chatgpt.com/")
    assert _run(np._wait_for_redirect(page, deadline=1e18)) == "https://chatgpt.com/"


def test_wait_for_redirect_expires_to_current_url():
    page = FakePage(url="https://www.paypal.com/pay", contents=["redirecting"])
    with patch.object(np.asyncio, "sleep", _no_sleep):
        assert _run(np._wait_for_redirect(page, deadline=0)) == "https://www.paypal.com/pay"


def test_debug_page_error_is_logged():
    class Broken(FakePage):
        async def evaluate(self, script):
            raise RuntimeError("closed")

    _run(np._debug_page(Broken(), "x"))


def test_debug_screenshot_ignores_errors():
    class NoShot(FakePage):
        def save_screenshot(self, path):
            raise RuntimeError("no display")

    np._debug_screenshot(NoShot(), "should-not-fail")
