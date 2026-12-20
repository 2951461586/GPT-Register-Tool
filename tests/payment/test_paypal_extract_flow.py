"""Fake-transport drive of ``PPLinkExtractor.extract()`` (2026-12-20 deep scan D2).

``paypal/extract.py`` was a single 1,119-line class at 27.3% line coverage whose
stripe/approve stage bodies had never been executed by a test.  The class was
split into ``extract_{proxy,checkout,stripe,approve}.py`` stage modules (thin
delegates keep every historical patch/`PPLinkExtractor.<method>` seam) and this
file drives the complete happy path plus the terminal failure branches over a
fake session / fake Checkout POST, so the stage bodies are exercised offline
(no real egress: every url is answered by ``_router``).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from sms_tool.paypal import extract_checkout
from sms_tool.paypal.extract import PPLinkExtractor
from sms_tool.paypal.proxy import PayPalProxyState
from sms_tool.payment.wire import CheckoutApprovalBlockedError, CheckoutNotZeroDueError
from sms_tool.transport import endpoints

CS_ID = "cs_test_1"
BA_URL = "https://www.paypal.com/agreements/approve?ba_token=BA-TOKEN-1"


class _Resp:
    def __init__(self, status_code: int = 200, payload: Any = None, text: str = ""):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = text

    def json(self) -> Any:
        return self._payload


class _FakeSession:
    def __init__(self) -> None:
        self.headers: dict[str, str] = {}
        self.proxies: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.closed = False
        self.approve_response: _Resp = _Resp(200, {"result": "approved"})
        self.init_response: _Resp = _Resp(
            200,
            {
                "payment_method_types": ["paypal"],
                "total_summary": {"due": 0, "currency": "eur"},
                "stripe_hosted_url": "https://checkout.stripe.com/c/pay/cs_test_1",
            },
        )
        self.poll_url: str = BA_URL

    def post(self, url: str, **kw: Any) -> _Resp:
        self.calls.append(("POST", url))
        if url.endswith(f"/{CS_ID}/init"):
            return self.init_response
        if url.endswith("/v1/payment_methods"):
            if self.init_response.status_code >= 400:
                return _Resp(self.init_response.status_code, {}, text="payment method error")
            return _Resp(200, {"id": "pm_test_1"})
        if url.endswith(f"/{CS_ID}/confirm"):
            return _Resp(200, {})
        if url == endpoints.CHATGPT_CHECKOUT_APPROVE:
            return self.approve_response
        if url == endpoints.CHATGPT_SENTINEL_PING:
            return _Resp(200, {})
        raise AssertionError(f"unexpected POST {url}")

    def get(self, url: str, **kw: Any) -> _Resp:
        self.calls.append(("GET", url))
        if url.endswith(f"/v1/payment_pages/{CS_ID}"):
            if self.poll_url:
                return _Resp(
                    200,
                    {
                        "next_action": {
                            "type": "redirect_to_url",
                            "redirect_to_url": {"url": self.poll_url},
                        }
                    },
                )
            return _Resp(200, {})
        raise AssertionError(f"unexpected GET {url}")

    def close(self) -> None:
        self.closed = True


@pytest.fixture
def fake_session() -> _FakeSession:
    return _FakeSession()


@pytest.fixture
def extractor(tmp_path: Path, fake_session: _FakeSession):
    state = PayPalProxyState(tmp_path / "paypal_proxy_state.json", enabled=False)
    ext = PPLinkExtractor(
        "at-test-1",
        checkout_proxy="http://exit-a.example.test:8080",
        provider_proxy="http://exit-b.example.test:8080",
        approve_proxy="http://exit-c.example.test:8080",
        target_country="DE",
        proxy_state=state,
        device_id="did-test-1",
    )
    return ext


def _checkout_post(records: list[Any] | None = None, *, payload: dict[str, Any] | None = None):
    body = payload or {
        "checkout_session_id": CS_ID,
        "processor_entity": "openai_ie",
        "publishable_key": "pk_test_1",
    }

    def fake(url, data, access_token, cookie_header, proxy, timeout, extra_headers=None, **kw):
        if records is not None:
            records.append((url, data, proxy, extra_headers))
        return _Resp(200, body)

    return fake


def test_happy_path_extracts_paypal_approve_url(extractor, fake_session):
    with (
        patch("sms_tool.paypal.extract._new_session", return_value=fake_session),
        patch.object(extract_checkout, "_checkout_post", side_effect=_checkout_post()),
        patch("sms_tool.sentinel.issue_sentinel_flow", return_value=SimpleNamespace(token="s-tok", so_token="so-tok")),
    ):
        result = extractor.extract()

    assert result["ok"] is True
    assert result["link_type"] == "paypal_ba_approve"
    assert result["url"] == BA_URL
    assert result["ba_token"] == "BA-TOKEN-1"
    assert result["cs_id"] == CS_ID
    assert result["amount"] == 0
    assert result["currency"] == "EUR"
    assert result["target_country"] == "DE"
    # The Stripe session (init/pm/confirm/poll) and the approve session were both closed.
    assert fake_session.closed is True
    post_urls = [u for m, u in fake_session.calls if m == "POST"]
    assert any(u.endswith("/init") for u in post_urls)
    assert endpoints.STRIPE_PAYMENT_METHODS in post_urls
    assert any(u.endswith("/confirm") for u in post_urls)
    assert endpoints.CHATGPT_CHECKOUT_APPROVE in post_urls
    assert ("GET", f"{endpoints.STRIPE_PAYMENT_PAGES}/{CS_ID}") in fake_session.calls


def test_oaics_checkout_short_circuits_as_chatgpt_link(extractor, fake_session):
    with (
        patch("sms_tool.paypal.extract._new_session", return_value=fake_session),
        patch.object(
            extract_checkout,
            "_checkout_post",
            side_effect=_checkout_post(
                payload={"checkout_session_id": "oaics_test_1", "processor_entity": "openai_llc"}
            ),
        ),
    ):
        result = extractor.extract()

    assert result["link_type"] == "chatgpt_checkout_link"
    assert result["cs_id"] == "oaics_test_1"
    assert result["side_effect_started"] is False
    assert fake_session.calls == []


def test_non_zero_due_init_gate_raises_when_enforced(extractor, fake_session):
    fake_session.init_response = _Resp(
        200,
        {"payment_method_types": ["paypal"], "total_summary": {"due": 500, "currency": "eur"}},
    )
    with (
        patch("sms_tool.paypal.extract._new_session", return_value=fake_session),
        pytest.raises(CheckoutNotZeroDueError),
    ):
        extractor._stripe_init(CS_ID, enforce_zero=True)
    assert not any(u.endswith("/v1/payment_methods") for _, u in fake_session.calls)


def test_stripe_init_rejects_checkout_without_paypal_method(extractor, fake_session):
    fake_session.init_response = _Resp(
        200,
        {"payment_method_types": ["card"], "total_summary": {"due": 0, "currency": "eur"}},
    )
    with (
        patch("sms_tool.paypal.extract._new_session", return_value=fake_session),
        pytest.raises(Exception) as excinfo,
    ):
        extractor._stripe_init(CS_ID, enforce_zero=True)
    assert "paypal" in str(excinfo.value).lower()


def test_blocked_approval_raises_terminal_blocked_error(extractor, fake_session):
    fake_session.approve_response = _Resp(409, {"result": "blocked"}, text="blocked")
    extractor.max_checkout_retries = 1
    with (
        patch("sms_tool.paypal.extract._new_session", return_value=fake_session),
        patch.object(extract_checkout, "_checkout_post", side_effect=_checkout_post()),
        patch("sms_tool.sentinel.issue_sentinel_flow", return_value=SimpleNamespace(token="t", so_token="")),
        pytest.raises(CheckoutApprovalBlockedError),
    ):
        extractor.extract()


def test_payment_method_without_pm_prefix_is_stage_failure(extractor, fake_session):
    class Sess(_FakeSession):
        def post(self, url: str, **kw: Any) -> _Resp:
            self.calls.append(("POST", url))
            if url.endswith(f"/{CS_ID}/init"):
                return fake_session.init_response
            return _Resp(200, {"id": "not_a_pm"})

    sess = Sess()
    extractor.max_stage_retries = 1
    extractor.max_checkout_retries = 1
    with (
        patch("sms_tool.paypal.extract._new_session", return_value=sess),
        patch.object(extract_checkout, "_checkout_post", side_effect=_checkout_post()),
        pytest.raises(Exception) as excinfo,
    ):
        extractor.extract()
    assert "payment_method" in str(excinfo.value)


def test_promotion_update_returns_false_on_http_error_and_true_on_success(tmp_path):
    records: list[Any] = []
    state = PayPalProxyState(tmp_path / "state.json", enabled=False)
    ext = PPLinkExtractor(
        "at-test-2",
        checkout_proxy="http://exit-a.example.test:8080",
        promotion_proxy="http://exit-promo.example.test:8080",
        target_country="DE",
        proxy_state=state,
    )
    assert ext.enable_promotion is True
    with patch.object(extract_checkout, "_checkout_post", return_value=_Resp(500, text="boom")):
        assert ext.checkout_update_promotion(CS_ID, "openai_ie") is False

    def ok(url, data, access_token, cookie_header, proxy, timeout, extra_headers=None, **kw):
        records.append((url, data, proxy))
        return _Resp(200, {"success": True})

    with patch.object(extract_checkout, "_checkout_post", side_effect=ok):
        assert ext.checkout_update_promotion(CS_ID, "openai_ie") is True
    assert records and records[0][0] == endpoints.CHATGPT_CHECKOUT_UPDATE
    assert records[0][2] == "http://exit-promo.example.test:8080"


def test_checkout_update_taxes_routes_through_provider_proxy(tmp_path):
    records: list[Any] = []
    state = PayPalProxyState(tmp_path / "state.json", enabled=False)
    ext = PPLinkExtractor(
        "at-test-3",
        checkout_proxy="http://exit-a.example.test:8080",
        provider_proxy="http://exit-b.example.test:8080",
        target_country="US",
        proxy_state=state,
    )

    def ok(url, data, access_token, cookie_header, proxy, timeout, extra_headers=None, **kw):
        records.append((url, data, proxy))
        return _Resp(200, {"ok": True})

    with patch.object(extract_checkout, "_checkout_post", side_effect=ok):
        assert ext._checkout_update_taxes(CS_ID, "openai_llc") is True
    assert records[0][0] == endpoints.CHATGPT_CHECKOUT_TAXES
    assert records[0][2] == "http://exit-b.example.test:8080"
    assert records[0][1]["billing_country"] == "US"


def test_poll_payment_page_returns_redirect_url(extractor, fake_session):
    fake_session.poll_url = BA_URL
    with (
        patch("sms_tool.paypal.extract._new_session", return_value=fake_session),
        patch.object(extract_checkout, "_checkout_post", side_effect=_checkout_post()),
    ):
        extractor._stripe_session = fake_session
        assert extractor._poll_payment_page(CS_ID, timeout_seconds=1) == BA_URL


def test_fresh_approval_sentinel_failure_is_advisory(extractor, fake_session):
    with patch("sms_tool.sentinel.issue_sentinel_flow", side_effect=RuntimeError("no sentinel")):
        assert extractor._fresh_approval_sentinel(fake_session) == {}
