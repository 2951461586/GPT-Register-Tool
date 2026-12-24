"""Offline tests for the in-process UPI Sentinel header contract.

The vendored Node bridge (``upi_link/_vendor``, mint-retry and the UPI-level
mint cache) was retired when ``sms_tool/sentinel`` gained the in-process
Sentinel VM: ``issue_checkout_sentinel`` owns the checkout mint cache now and
``issue_sentinel_flow`` mints the flow-bound main token. This file pins what
``_upi_sentinel_headers`` still guarantees on top of that:

* a browser-issued ``supplied_token`` is passed through untouched (never
  replaced by a locally minted one);
* a non-live / fake session or a missing device id mints nothing (the offline
  suite must never reach the network);
* a mint failure degrades to ``{}`` -- Sentinel is advisory and must not abort
  an otherwise valid Checkout;
* the approve flow keeps its own main token but reuses the
  ``chatgpt_checkout`` mint's SO, because the approve gate reads the checkout SO.
"""

from __future__ import annotations

from types import SimpleNamespace

from sms_tool.upi_link import sentinel as S
from sms_tool.upi_link.constants import UPI_SENTINEL_APPROVAL_FLOW, UPI_SENTINEL_CHECKOUT_FLOW


class _Issued(SimpleNamespace):
    token: str
    so_token: str


def _live(monkeypatch, *, cookie: str = "oai-did=did") -> None:
    monkeypatch.setattr(S, "_upi_session_is_live", lambda session: True)
    monkeypatch.setattr(S, "_upi_session_cookie_header", lambda session, device_id: cookie)


def test_supplied_token_is_passed_through_without_minting(monkeypatch):
    _live(monkeypatch)
    monkeypatch.setattr(
        S,
        "issue_checkout_sentinel",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not mint")),
    )
    monkeypatch.setattr(
        S,
        "issue_sentinel_flow",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not mint")),
    )

    headers = S._upi_sentinel_headers(object(), "did", "http://p:1", supplied_token="  BROWSER  ")

    assert headers == {"OpenAI-Sentinel-Token": "BROWSER"}


def test_missing_device_id_mints_nothing(monkeypatch):
    _live(monkeypatch)
    monkeypatch.setattr(
        S,
        "issue_checkout_sentinel",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not mint")),
    )

    assert S._upi_sentinel_headers(object(), "", "http://p:1") == {}


def test_non_live_session_mints_nothing(monkeypatch):
    _live(monkeypatch)
    monkeypatch.setattr(S, "_upi_session_is_live", lambda session: False)
    monkeypatch.setattr(
        S,
        "issue_checkout_sentinel",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("must not mint")),
    )

    assert S._upi_sentinel_headers(object(), "did", "http://p:1") == {}


def test_mint_failure_degrades_to_empty_headers(monkeypatch):
    _live(monkeypatch)

    def boom(**kwargs):
        raise RuntimeError("sentinel runtime missing")

    monkeypatch.setattr(S, "issue_sentinel_flow", boom)

    assert S._upi_sentinel_headers(object(), "did", "http://p:1") == {}


def test_empty_token_degrades_to_empty_headers(monkeypatch):
    _live(monkeypatch)
    monkeypatch.setattr(S, "issue_sentinel_flow", lambda **kwargs: _Issued(token="", so_token=""))

    assert S._upi_sentinel_headers(object(), "did", "http://p:1") == {}


def test_checkout_flow_returns_the_pair_from_one_mint(monkeypatch):
    _live(monkeypatch)
    calls: list[str] = []

    def checkout(**kwargs):
        calls.append("checkout")
        return _Issued(token="MAIN", so_token="SO")

    monkeypatch.setattr(S, "issue_checkout_sentinel", checkout)
    monkeypatch.setattr(
        S,
        "issue_sentinel_flow",
        lambda **kwargs: (_ for _ in ()).throw(AssertionError("checkout must not use the flow mint")),
    )

    headers = S._upi_sentinel_headers(object(), "did", "http://p:1", flow=UPI_SENTINEL_CHECKOUT_FLOW)

    assert calls == ["checkout"]
    assert headers == {"OpenAI-Sentinel-Token": "MAIN", "OpenAI-Sentinel-SO-Token": "SO"}


def test_approve_flow_reuses_the_checkout_so(monkeypatch):
    _live(monkeypatch)

    monkeypatch.setattr(
        S,
        "issue_sentinel_flow",
        lambda **kwargs: _Issued(token="APPROVE", so_token="APPROVE-SO"),
    )
    monkeypatch.setattr(
        S,
        "issue_checkout_sentinel",
        lambda **kwargs: _Issued(token="CHECKOUT", so_token="CHECKOUT-SO"),
    )

    headers = S._upi_sentinel_headers(object(), "did", "http://p:1", flow=UPI_SENTINEL_APPROVAL_FLOW)

    assert headers["OpenAI-Sentinel-Token"] == "APPROVE"
    assert headers["OpenAI-Sentinel-SO-Token"] == "CHECKOUT-SO"


def test_approve_flow_falls_back_to_its_own_so_when_checkout_mint_fails(monkeypatch):
    _live(monkeypatch)
    monkeypatch.setattr(
        S,
        "issue_sentinel_flow",
        lambda **kwargs: _Issued(token="APPROVE", so_token="APPROVE-SO"),
    )

    def boom(**kwargs):
        raise RuntimeError("runtime missing")

    monkeypatch.setattr(S, "issue_checkout_sentinel", boom)

    headers = S._upi_sentinel_headers(object(), "did", "http://p:1", flow=UPI_SENTINEL_APPROVAL_FLOW)

    assert headers["OpenAI-Sentinel-Token"] == "APPROVE"
    assert headers["OpenAI-Sentinel-SO-Token"] == "APPROVE-SO"
