"""The three product lines beyond the subscription checkout: credits, redeem, upgrade."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from sms_tool.payment import upgrade as upgrade_proto
from sms_tool.payment.checkout_variants import (
    build_credit_checkout_payload,
    build_redeem_checkout_payload,
    create_credit_checkout,
    create_redeem_checkout,
)
from sms_tool.payment.protocol_pay_common import ProtocolPaymentError

_PK = "pk_live_synthetic"


class _Resp:
    def __init__(self, status_code: int = 200, data: object = None) -> None:
        self.status_code = status_code
        self._data = data
        self.text = json.dumps(data) if isinstance(data, (dict, list)) else ""

    def json(self) -> object:
        if self._data is None:
            raise ValueError("no json")
        return self._data


def _checkout_body() -> dict[str, object]:
    return {"checkout_session_id": "cs_live_abc123", "publishable_key": _PK, "processor_entity": "openai_llc"}


# ─── payloads ────────────────────────────────────────────────────────────────


def test_credit_payload_uses_the_codex_credit_entry_point():
    payload = build_credit_checkout_payload(quantity=500, country="ph", account_id="acct_1")
    assert payload["entry_point"] == "codex_credit_purchase_modal"
    assert payload["checkout_ui_mode"] == "custom"
    assert payload["credit_purchase_data"] == {"quantity": 500, "unit": "credit", "account_id": "acct_1"}
    assert payload["billing_details"] == {"country": "PH", "currency": "PHP"}
    assert payload["cancel_url"].endswith("/settings/usage")


def test_credit_quantity_must_be_a_positive_multiple_of_250():
    assert build_credit_checkout_payload(quantity=250)["credit_purchase_data"]["quantity"] == 250
    for bad in (0, -250, 300):
        with pytest.raises(ProtocolPaymentError) as exc:
            build_credit_checkout_payload(quantity=bad)
        assert exc.value.error_code == "invalid_credit_quantity"


def test_credit_payload_carries_the_discount_offer_only_when_given():
    assert "discount_offer_id" not in build_credit_checkout_payload(quantity=500)["credit_purchase_data"]
    offered = build_credit_checkout_payload(quantity=500, discount_offer_id="credit-volume-v1")
    assert offered["credit_purchase_data"]["discount_offer_id"] == "credit-volume-v1"


def test_redeem_payload_pins_an_empty_promo_code_and_paid_currency_flag():
    payload = build_redeem_checkout_payload(plan="pro", country="US")
    assert payload["entry_point"] == "direct_purchase_redirect"
    assert payload["plan_name"] == "chatgptpro"
    # Empty string (not absent): an absent field lets the account-level promo apply.
    assert payload["promo_code"] == ""
    assert payload["billing_details"]["shouldUsePaidSubscriptionBillingCurrency"] is True


def test_redeem_payload_rejects_an_unknown_plan():
    with pytest.raises(ProtocolPaymentError) as exc:
        build_redeem_checkout_payload(plan="enterprise")
    assert exc.value.error_code == "unsupported_checkout_plan"


# ─── creation through the shared session helper ──────────────────────────────


def test_create_credit_checkout_posts_the_payload_and_returns_the_session():
    seen: dict[str, Any] = {}

    def post(url, body, *_args, **_kwargs):
        seen["url"] = url
        seen["body"] = body
        return _Resp(200, _checkout_body())

    result = create_credit_checkout(quantity=250, access_token="at_x", account_id="acct_1", checkout_post_fn=post)
    assert result["ok"] is True
    assert result["checkout_session_id"] == "cs_live_abc123"
    assert result["publishable_key"] == _PK
    assert result["checkout_url"].endswith("cs_live_abc123")
    assert seen["body"]["entry_point"] == "codex_credit_purchase_modal"


def test_create_redeem_checkout_reports_the_plan_name():
    result = create_redeem_checkout(
        plan="plus",
        access_token="at_x",
        checkout_post_fn=lambda *_a, **_k: _Resp(200, _checkout_body()),
    )
    assert result["ok"] is True
    assert result["plan_name"] == "chatgptplusplan"


def test_variant_creation_requires_an_access_token():
    with pytest.raises(ProtocolPaymentError) as exc:
        create_redeem_checkout(plan="plus", access_token="")
    assert exc.value.error_code == "missing_access_token"


# ─── upgrade (proration) ─────────────────────────────────────────────────────


def test_preview_upgrade_reads_the_preview_endpoint_and_never_posts():
    calls: list[str] = []

    def get(url, *_args, **_kwargs):
        calls.append(url)
        return _Resp(200, {"amount_due": 18000, "currency": "usd"})

    out = upgrade_proto.preview_upgrade(
        plan="pro",
        access_token="at_x",
        account_id="acct_1",
        get_fn=get,
    )
    assert out["ok"] is True and out["state"] == "preview"
    assert out["plan_name"] == "chatgptpro"
    assert out["amount_due"] == 18000
    assert "/subscriptions/update/preview" in calls[0]
    assert "updated_plan=chatgptpro" in calls[0] and "account_id=acct_1" in calls[0]


def test_submit_upgrade_without_confirm_only_previews():
    posted: list[object] = []
    out = upgrade_proto.submit_upgrade(
        plan="pro",
        access_token="at_x",
        confirm=False,
        get_fn=lambda *_a, **_k: _Resp(200, {"amount_due": 1}),
        post_fn=lambda *a, **k: posted.append(a) or _Resp(200, {}),
    )
    assert out["state"] == "preview" and out["confirmed"] is False
    assert posted == []


def test_submit_upgrade_with_confirm_posts_a_fresh_mutation():
    bodies: list[dict[str, Any]] = []

    def post(url, body, *_args, **_kwargs):
        bodies.append({"url": url, **body})
        return _Resp(200, {"ok": True})

    out = upgrade_proto.submit_upgrade(
        plan="pro_lite",
        access_token="at_x",
        confirm=True,
        account_id="acct_1",
        payment_method_id="pm_1",
        post_fn=post,
    )
    assert out["ok"] is True and out["state"] == "submitted"
    body = bodies[0]
    assert str(body["url"]).endswith("/backend-api/subscriptions/update")
    assert body["updated_plan"] == "chatgptprolite"
    assert body["payment_method_id"] == "pm_1"
    assert body["flow_id"] and body["mutation_attempt_id"]
    assert body["flow_id"] != body["mutation_attempt_id"]


def test_submit_upgrade_http_error_is_reported_not_raised():
    out = upgrade_proto.submit_upgrade(
        plan="pro",
        access_token="at_x",
        confirm=True,
        post_fn=lambda *_a, **_k: _Resp(409, {"detail": "plan change in progress"}),
    )
    assert out["ok"] is False and out["state"] == "failed"
    assert out["error_code"] == "upgrade_http_409"
    assert out["retryable"] is False


def test_fetch_subscription_reads_plan_type_from_the_entitlement():
    out = upgrade_proto.fetch_subscription(
        access_token="at_x",
        account_id="acct_1",
        get_fn=lambda *_a, **_k: _Resp(200, {"entitlement": {"subscription_plan": "Plus"}}),
    )
    assert out["plan_type"] == "plus"
    assert isinstance(SimpleNamespace(ok=out["ok"]).ok, bool)


# ─── subscription checkout link creation (dialog 订阅直充) ─────────────────────


def _command_context(token: str = "at_x") -> Any:
    from sms_tool.commands import payment as payment_commands

    return payment_commands.PaymentCommandContext(
        read_email_file=lambda _: [],
        payment_method=lambda _: "direct_card",
        resolve_access_token=lambda _: (token, {"account_id": "acct_1", "cookie_header": "oai-did=did"}),
        payment_stage_args=lambda *_: (None, None, None, None),
        promotion_proxy_arg=lambda *_: None,
        stage_country_overrides=lambda *_: {},
        payment_country=lambda *_: "US",
        protocol_proxy_pool=lambda: [],
        has_explicit_payment_proxy=lambda _: False,
    )


def test_create_plan_checkout_link_forwards_plan_promo_and_country(monkeypatch):
    from sms_tool.commands import payment as payment_commands

    seen: dict[str, Any] = {}

    def fake_create(**kwargs: Any) -> dict[str, Any]:
        seen.update(kwargs)
        return {
            "ok": True,
            "plan": kwargs["plan"],
            "checkout_url": "https://checkout.stripe.com/c/pay/cs_live_x",
            "publishable_key": _PK,
            "checkout_session_id": "cs_live_x",
        }

    monkeypatch.setattr(
        payment_commands,
        "_link_manager",
        lambda: SimpleNamespace(
            ProtocolPaymentError=ProtocolPaymentError,
            create_plan_checkout=fake_create,
        ),
    )
    args = SimpleNamespace(
        create_plan_checkout="pro_lite",
        plan_promo=True,
        checkout_country="jp",
        target_country=None,
        proxy="",
        refresh_timeout=30,
    )
    payment_commands.create_plan_checkout_link(args, _command_context())

    assert seen["plan"] == "pro_lite"
    assert seen["promo"] is True
    assert seen["country"] == "JP"
    assert seen["access_token"] == "at_x"


def test_protocol_card_payment_passes_an_empty_key_through_to_the_domain_default(monkeypatch):
    from sms_tool.commands import payment as payment_commands

    captured: dict[str, Any] = {}

    def fake_execute(url: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        captured["url"] = url
        return {"ok": True, "status": "read_only"}

    monkeypatch.setattr(
        payment_commands,
        "_link_manager",
        lambda: SimpleNamespace(
            ProtocolPaymentError=ProtocolPaymentError,
            execute_protocol_card_payment=fake_execute,
        ),
    )
    args = SimpleNamespace(
        protocol_card_quote=True,
        protocol_read_only=False,
        checkout_url="https://checkout.stripe.com/c/pay/cs_live_x",
        stripe_publishable_key=None,
        payment_method_id=None,
        card_file=None,
        checkout_country="US",
        target_country=None,
        provider_proxy=None,
        checkout_proxy=None,
        proxy="",
        refresh_timeout=30,
    )
    payment_commands.protocol_card_payment(args, _command_context())

    assert captured["publishable_key"] == ""
    assert captured["quote_only"] is True


def test_execute_protocol_card_payment_defaults_the_publishable_key(monkeypatch):
    from sms_tool.payment import protocol_pay

    seen: dict[str, Any] = {}
    monkeypatch.setattr(
        protocol_pay,
        "quote_team_hosted_checkout",
        lambda _url, **kwargs: (seen.update(kwargs), {"ok": True})[1],
    )
    protocol_pay.execute_protocol_card_payment(
        "https://checkout.stripe.com/c/pay/cs_live_x", publishable_key="", quote_only=True
    )

    assert seen["publishable_key"] == protocol_pay.DEFAULT_STRIPE_PK


def test_quote_with_checkout_plan_reports_catalog_price_without_guarding(monkeypatch):
    from sms_tool.commands import payment as payment_commands

    monkeypatch.setattr(
        "sms_tool.payment.pricing_config.fetch_pricing_config",
        lambda *_a, **_k: {"plus": {"month": {"amount": 20, "tax": "inclusive", "psp_amount": 20}}},
    )
    captured: dict[str, Any] = {}

    def fake_execute(url: str, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"ok": True, "status": "read_only", "amount_minor": 0, "currency": "USD"}

    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(
        payment_commands,
        "_link_manager",
        lambda: SimpleNamespace(
            ProtocolPaymentError=ProtocolPaymentError,
            execute_protocol_card_payment=fake_execute,
        ),
    )
    monkeypatch.setattr(payment_commands, "_emit_desktop_ipc", lambda payload, _args: emitted.append(dict(payload)))
    monkeypatch.setattr(payment_commands.sys, "stdout", SimpleNamespace(write=lambda _text: None))

    args = SimpleNamespace(
        protocol_card_quote=True,
        protocol_read_only=False,
        checkout_url="https://chatgpt.com/checkout/openai_llc/oaics_trial",
        stripe_publishable_key=None,
        payment_method_id=None,
        card_file=None,
        checkout_country="US",
        target_country=None,
        provider_proxy=None,
        checkout_proxy=None,
        proxy="",
        refresh_timeout=30,
        checkout_plan="plus",
    )
    payment_commands.protocol_card_payment(args, _command_context())

    # Quote: the catalog price is display-only, never the payment guard.
    assert captured["expected_amount_minor"] is None
    assert captured["quote_only"] is True
    assert emitted and emitted[0]["plan_amount_minor"] == 2000
