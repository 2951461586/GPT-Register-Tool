"""Offline tests for ``sms_tool.payment.capability_browser``.

Playwright is never started for real: ``_load_sync_playwright`` is replaced with
a context-manager fake so the cookie/header routing, the checkout fetch and the
status-code error mapping run against an in-memory page object.
"""

from __future__ import annotations

from typing import Any, cast

import pytest

from sms_tool.payment import capability_browser as cb
from sms_tool.payment.capability import CapabilityProbeError
from sms_tool.payment.checkout_contract import CheckoutRequestContract, CheckoutSessionContract


def _contract() -> CheckoutRequestContract:
    return CheckoutRequestContract.for_payment_method("paypal", billing_country="US", currency="USD")


def test_cookies_from_header_splits_and_adds_device_id() -> None:
    cookies = cb._cookies_from_header('a=1; b="2"; a=dup; bad=', "did-1")
    assert cookies == [
        {"name": "a", "value": "1", "url": cb._CHATGPT_ORIGIN},
        {"name": "b", "value": "2", "url": cb._CHATGPT_ORIGIN},
        {"name": "oai-did", "value": "did-1", "url": cb._CHATGPT_ORIGIN},
    ]
    assert cb._cookies_from_header("oai-did=keep", "other") == [
        {"name": "oai-did", "value": "keep", "url": cb._CHATGPT_ORIGIN}
    ]


def test_playwright_proxy_parsing() -> None:
    assert cb._playwright_proxy(None) is None
    assert cb._playwright_proxy("not a url") is None
    proxy = cb._playwright_proxy("socks5h://u%40x:p%2B1@host:1080")
    assert proxy == {"server": "socks5://host:1080", "username": "u@x", "password": "p+1"}


def test_init_clamps_timeout_and_delegates_to_protocol() -> None:
    transport = cb.BrowserCapabilityTransport(timeout_ms=1)
    assert transport.timeout_ms == 10_000
    transport2 = cb.BrowserCapabilityTransport(timeout_ms="oops")  # pyright: ignore[reportArgumentType]
    assert transport2.timeout_ms == 45_000
    assert transport2.timeout_ms == 45_000
    assert cb.BrowserCapabilityTransport(timeout_ms=999_999).timeout_ms == 120_000

    class FakeProtocol:
        def stripe_init(self, *a, **k):
            return "init"

        def custom_checkout_session(self, *a, **k):
            return "cs"

        def stripe_elements(self, *a, **k):
            return "el"

        def payment_methods_signal(self, *a, **k):
            return "sig"

    transport2._protocol = FakeProtocol()  # pyright: ignore[reportAttributeAccessIssue]
    assert transport2.stripe_init() == "init"
    assert transport2.custom_checkout_session() == "cs"
    assert transport2.stripe_elements() == "el"
    assert transport2.payment_methods_signal() == "sig"


class _FakeRoute:
    def __init__(self, url: str, headers: dict | None = None, headers_raises: bool = False) -> None:
        self.request = self
        self.url = url
        self._headers = headers or {"accept": "application/json"}
        self._raises = headers_raises
        self.continued: list = []
        self.headers = {"fallback": "1"}

    def all_headers(self) -> dict:
        if self._raises:
            raise RuntimeError("no headers")
        return self._headers

    def continue_(self, headers: dict | None = None) -> None:
        self.continued.append(headers)


class _FakeBrowserPage:
    def __init__(self, fetched: dict, extra_routes: bool = False) -> None:
        self._fetched = fetched
        self.routes: list = []
        self.goto_calls: list = []
        self._extra_routes = extra_routes

    def route(self, pattern: str, handler) -> None:
        self.routes.append((pattern, handler))
        if self._extra_routes:
            # non-backend route -> continue_ with no args
            handler(_FakeRoute("https://example.com/a.js"))
            # backend route where all_headers raises -> fallback headers + auth + device
            handler(_FakeRoute("https://chatgpt.com/backend-api/me", headers_raises=True))

    def goto(self, url: str, **kwargs) -> None:
        self.goto_calls.append((url, kwargs))

    def wait_for_timeout(self, ms: int) -> None:
        pass

    def evaluate(self, js: str, args: dict) -> dict:
        return self._fetched


class _FakeBrowserContext:
    def __init__(self, page: _FakeBrowserPage) -> None:
        self._page = page
        self.cookies_added: list = []

    def add_cookies(self, cookies) -> None:
        self.cookies_added.append(cookies)

    def new_page(self) -> _FakeBrowserPage:
        return self._page


class _FakeBrowser:
    def __init__(self, context: _FakeBrowserContext) -> None:
        self._context = context
        self.closed = False

    def new_context(self, **kwargs) -> _FakeBrowserContext:
        self.kwargs = kwargs
        return self._context

    def close(self) -> None:
        self.closed = True


def _install_fake_playwright(monkeypatch, page: _FakeBrowserPage, *, launch_raises: Exception | None = None):
    browser = _FakeBrowser(_FakeBrowserContext(page))
    state: dict[str, Any] = {"browser": browser}

    class _PW:
        chromium = self_chromium = None

        def __init__(self) -> None:
            self.chromium = SimpleChromium()

    class SimpleChromium:
        def launch(self, **kwargs):
            if launch_raises is not None:
                raise launch_raises
            state["launch_kwargs"] = kwargs
            return browser

    class _Manager:
        def __enter__(self):
            return _PW()

        def __exit__(self, *exc):
            return None

    monkeypatch.setattr(cb, "_load_sync_playwright", lambda: lambda: _Manager())
    return state


class _FakeLaunchError(Exception):
    pass


def test_create_checkout_success_routes_headers_and_parses_session(monkeypatch) -> None:
    page = _FakeBrowserPage(
        {
            "status": 200,
            "body": '{"checkout_session_id":"cs_test_1","publishable_key":"pk_test_x","processor_entity":"openai_llc"}',
        },
        extra_routes=True,
    )
    state = _install_fake_playwright(monkeypatch, page)
    transport = cb.BrowserCapabilityTransport(fingerprint={"locale": "en-US", "timezone": "UTC"}, timeout_ms=1000)
    result = transport.create_checkout(
        _contract(),
        access_token="at-secret",
        auth_context={"cookie_header": "a=1", "device_id": "did-1"},
        proxy="http://u:p@127.0.0.1:8000",
        timeout=30,
    )
    assert isinstance(result, CheckoutSessionContract)
    assert result.checkout_session_id == "cs_test_1"
    assert state["browser"].closed is True
    assert "proxy" in state["launch_kwargs"]


def test_create_checkout_maps_http_errors_and_body_errors(monkeypatch) -> None:
    # 400 -> checkout_risk_blocked, non-retryable
    page = _FakeBrowserPage({"status": 400, "body": '{"detail":"unusual activity"}'})
    _install_fake_playwright(monkeypatch, page)
    with pytest.raises(CapabilityProbeError) as exc:
        cb.BrowserCapabilityTransport().create_checkout(
            _contract(), access_token="at", auth_context={}, proxy="", timeout=10
        )
    assert exc.value.error_code == "checkout_risk_blocked" and exc.value.retryable is False

    # 503 -> checkout_failed, retryable
    page = _FakeBrowserPage({"status": 503, "body": "not json"})
    _install_fake_playwright(monkeypatch, page)
    with pytest.raises(CapabilityProbeError) as exc:
        cb.BrowserCapabilityTransport().create_checkout(
            _contract(), access_token="at", auth_context=cast(Any, None), proxy="", timeout=10
        )
    assert exc.value.error_code == "checkout_failed" and exc.value.retryable is True

    # 200 with non-object JSON -> CheckoutContractError -> CapabilityProbeError
    page = _FakeBrowserPage({"status": 200, "body": "[]"})
    _install_fake_playwright(monkeypatch, page)
    with pytest.raises(CapabilityProbeError):
        cb.BrowserCapabilityTransport().create_checkout(
            _contract(), access_token="at", auth_context={}, proxy="", timeout=10
        )


def test_create_checkout_wraps_launch_exception(monkeypatch) -> None:
    page = _FakeBrowserPage({})
    _install_fake_playwright(monkeypatch, page, launch_raises=RuntimeError("boom"))
    with pytest.raises(CapabilityProbeError) as exc:
        cb.BrowserCapabilityTransport().create_checkout(
            _contract(), access_token="at", auth_context={}, proxy="", timeout=10
        )
    assert exc.value.error_code == "checkout_browser_failed" and exc.value.retryable is True


def test_browser_available_and_fallback_transport(monkeypatch) -> None:
    monkeypatch.setattr(cb, "_load_sync_playwright", lambda: object())
    assert cb.browser_available() is True
    assert isinstance(cb.browser_fallback_transport(timeout_ms=15_000), cb.BrowserCapabilityTransport)

    def missing():
        raise ImportError("no playwright")

    monkeypatch.setattr(cb, "_load_sync_playwright", missing)
    assert cb.browser_available() is False
    assert cb.browser_fallback_transport() is None
