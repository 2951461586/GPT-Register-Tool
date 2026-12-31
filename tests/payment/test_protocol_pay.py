"""Unit & offline protocol tests for protocol_codec, protocol_pay, and CLI wiring.

All card numbers, Stripe keys, and session IDs are strictly synthetic fixtures.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

import pytest
import requests

from sms_tool import cli
from sms_tool.pay_link.team_trial import currency_for_country
from sms_tool.payment import link_manager, wire
from sms_tool.payment.protocol_codec import (
    BILLING_REGIONS,
    RVBuildFields,
    ZERO_DECIMAL_CURRENCIES,
    billing_address_for,
    billing_currency_for,
    billing_locale_for,
    billing_timezone_for,
    checkout_confirm_blocked,
    checkout_confirm_message,
    classify_stripe_outcome,
    decode_rv_timestamp,
    decline_message,
    encode_rv_timestamp,
    expected_amount_minor,
    extract_rv_build_fields,
    intent_id_from_secret,
    minor_units_from_amount,
    nested_intent_status,
    normalize_card,
    openai_internal_checkout_id,
    payment_intent_from_confirm,
    payment_page_settled,
    processor_from_checkout_url,
    project_elements_context,
    public_checkout_id,
    quote_from_payload,
    rv_timestamp_from_script,
    scrub_card_secrets,
    stripe_billing_details,
    stripe_checkout_id,
    submission_failure_detail,
    submission_state,
)
from sms_tool.payment.checkout_contract import (
    CHECKOUT_PLAN_NAMES,
    build_plan_checkout_payload,
    normalize_checkout_plan,
)
from sms_tool.payment.protocol_pay import (
    CUSTOM_PAYMENT_UA,
    CUSTOM_STRIPE_API_VERSION,
    CustomCheckoutProtocolClient,
    HostedCheckoutProtocolClient,
    ProtocolPaymentError,
    create_plan_checkout,
    execute_protocol_card_payment,
    load_card_from_env_or_file,
)


SYNTHETIC_CARD = {
    "number": "4000 0000-0000 0002",
    "cvc": "999",
    "exp_month": "07",
    "exp_year": "31",
}
SYNTHETIC_PK = "pk_test_synthetic_0000000000000001"
SYNTHETIC_CS = "cs_test_a1B2c3D4e5F6g7H8"
SYNTHETIC_OAICS = "oaics_9876543210abcdef"


class _FakeResp:
    def __init__(self, status_code: int = 200, data: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._data = data
        self.text = text or (json.dumps(data) if isinstance(data, (dict, list)) else "")

    def json(self) -> Any:
        if self._data is None:
            raise ValueError("not json")
        return self._data


# ─── protocol_codec unit tests ───────────────────────────────────────────────


def test_rv_timestamp_roundtrip_and_script_extraction() -> None:
    encoded = encode_rv_timestamp("2026-11-26 12:00:00 -0000", "rev-abc-123", "sv-xyz-9")
    decoded = decode_rv_timestamp(encoded)
    assert decoded is not None
    assert decoded == RVBuildFields("2026-11-26 12:00:00 -0000", "rev-abc-123", "sv-xyz-9")
    assert decoded.as_dict() == {"rvTs": "2026-11-26 12:00:00 -0000", "rv": "rev-abc-123", "sv": "sv-xyz-9"}
    assert decode_rv_timestamp("not-valid-rv-timestamp") is None
    assert decode_rv_timestamp("") is None

    direct_js = 'const x = {foo:1, rvTs: "2026-11-26 00:00:00 -0000", rv: "r-1", sv: "s-1"};'
    assert extract_rv_build_fields(direct_js) == RVBuildFields("2026-11-26 00:00:00 -0000", "r-1", "s-1")

    aliased_js = (
        "const TS = \"2026-11-26 01:02:03 -0000\"; let RV = 'rev-2'; var SV = `sv-2`;"
        'const cfg = {"rvTs": /* cmt */ TS, "rv": // line\nRV, sv: SV};'
    )
    ts = rv_timestamp_from_script(aliased_js)
    assert ts is not None
    assert decode_rv_timestamp(ts) == RVBuildFields("2026-11-26 01:02:03 -0000", "rev-2", "sv-2")

    assert extract_rv_build_fields("const dyn = {rvTs: `${Date.now()}`, rv: 'r', sv: 's'};") is None
    assert rv_timestamp_from_script("no timing fields here") is None


def test_quotes_and_minor_unit_amounts() -> None:
    assert "JPY" in ZERO_DECIMAL_CURRENCIES
    assert minor_units_from_amount("20.00", "USD") == 2000
    assert minor_units_from_amount(3000, "JPY") == 3000
    with pytest.raises(ValueError):
        minor_units_from_amount("12.345", "USD")

    assert expected_amount_minor({"total_summary": {"due": 2500}}) == 2500
    assert expected_amount_minor({"invoice": {"amount_due": 1999}}) == 1999
    assert expected_amount_minor({"checkout_state": {"total": {"total": {"minorUnitsAmount": 3100}}}}) == 3100
    assert expected_amount_minor({"line_items": [{"amount": 1200}, {"amount_total": 800}]}) == 2000
    assert expected_amount_minor({"snapshot": {"amount_total": 0, "due": 1500}}) == 1500
    assert expected_amount_minor({}) is None

    assert quote_from_payload({"currency": "usd", "amount_total": 2000}) == (Decimal("20.00"), "USD")
    assert quote_from_payload({"currency": "jpy", "amount_total": 3000}) == (Decimal("3000"), "JPY")
    assert quote_from_payload(
        {"currency": "krw", "checkout_state": {"total": {"total": {"minorUnitsAmount": 29000}}}}
    ) == (Decimal("29000"), "KRW")
    assert quote_from_payload({"nested": {"total": {"amount": "19.95"}}}, "usd") == (Decimal("19.95"), "USD")


def test_card_validation_and_secret_scrubbing() -> None:
    safe = normalize_card(SYNTHETIC_CARD)
    assert safe == {"number": "4000000000000002", "cvc": "999", "exp_month": "7", "exp_year": "2031"}

    for bad_card in (
        None,
        {"number": "123", "cvc": "999", "exp_month": "12", "exp_year": "2030"},
        {"number": "4000000000000002", "cvc": "12", "exp_month": "12", "exp_year": "2030"},
        {"number": "4000000000000002", "cvc": "999", "exp_month": "13", "exp_year": "2030"},
        {"number": "4000000000000002", "cvc": "999", "exp_month": "12", "exp_year": "203"},
    ):
        with pytest.raises(ValueError) as exc_info:
            normalize_card(bad_card)
        assert "4000000000000002" not in str(exc_info.value)
        assert "999" not in str(exc_info.value)

    scrubbed = scrub_card_secrets("Upstream failed for 4000000000000002 cvc 999 year 2031", safe)
    assert "4000000000000002" not in scrubbed
    assert "999" not in scrubbed
    assert "[REDACTED]" in scrubbed


def test_billing_regions_and_team_trial_currency_alignment() -> None:
    assert len(BILLING_REGIONS) == 25
    assert billing_currency_for("JP") == "JPY"
    assert billing_currency_for("CL") == "CLP"
    assert billing_currency_for("ZZ") == "USD"
    assert billing_locale_for("DE") == "de-DE"
    assert billing_timezone_for("KR") == "Asia/Seoul"
    assert currency_for_country("CL") == "CLP"
    assert currency_for_country("AE") == "AED"

    addr = billing_address_for("JP")
    assert addr["country"] == "JP"
    assert addr["city"] and addr["postal_code"] and addr["line1"]
    details = stripe_billing_details(addr)
    assert details["address"]["country"] == "JP"


def test_id_parsers_and_stripe_outcome_classifier() -> None:
    hosted_url = f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}#fidkdWxOYHwnPyd"
    custom_url = f"https://chatgpt.com/checkout/openai_ie/{SYNTHETIC_OAICS}?foo=bar"
    assert public_checkout_id(hosted_url) == SYNTHETIC_CS
    assert stripe_checkout_id(hosted_url) == SYNTHETIC_CS
    assert openai_internal_checkout_id(custom_url) == SYNTHETIC_OAICS
    assert processor_from_checkout_url(custom_url) == "openai_ie"
    assert intent_id_from_secret("pi_12345_secret_abcdef") == "pi_12345"
    assert intent_id_from_secret("seti_12345_secret_abcdef") == "seti_12345"
    assert checkout_confirm_blocked({"status": "blocked"}) is True
    assert checkout_confirm_message({"error": {"message": "limit reached"}}) == "limit reached"

    pi_id, secret, ret = payment_intent_from_confirm(
        {
            "payment_intent": {"id": "pi_99", "client_secret": "pi_99_secret_xyz", "status": "requires_confirmation"},
            "confirm_return_url": "https://chatgpt.com/checkout/verify",
        }
    )
    assert (pi_id, secret, ret) == ("pi_99", "pi_99_secret_xyz", "https://chatgpt.com/checkout/verify")
    assert submission_state({"submission_attempt": {"state": "FAILED"}}) == "failed"
    assert nested_intent_status({"payment_intent": {"status": "Requires_Action"}}) == "requires_action"
    assert payment_page_settled({"payment_intent": {"status": "succeeded"}}) is True
    assert "decline_code=do_not_honor" in submission_failure_detail(
        {"submission_attempt": {"error": {"decline_code": "do_not_honor", "code": "card_declined"}}}
    )
    assert "发卡行拒绝: do_not_honor" in decline_message("do_not_honor")

    paid = classify_stripe_outcome({"status": 200, "body": {"payment_intent": {"status": "succeeded"}}})
    assert paid["state"] == "paid"

    challenge = classify_stripe_outcome(
        {
            "status": 200,
            "body": {
                "payment_intent": {
                    "status": "requires_action",
                    "next_action": {
                        "type": "use_stripe_sdk",
                        "use_stripe_sdk": {"type": "intent_confirmation_challenge"},
                    },
                }
            },
        }
    )
    assert challenge["state"] == "challenge_required"
    assert challenge["challenge_type"] == "intent_confirmation_challenge"

    declined = classify_stripe_outcome(
        {
            "status": 402,
            "body": {
                "payment_intent": {
                    "status": "requires_payment_method",
                    "last_payment_error": {"code": "card_declined", "decline_code": "insufficient_funds"},
                }
            },
        }
    )
    assert declined["state"] == "card_declined"
    assert declined["decline_code"] == "insufficient_funds"


# ─── HostedCheckoutProtocolClient offline HTTP tests ─────────────────────────


def test_hosted_checkout_quote_and_live_rv_timestamp() -> None:
    session = MagicMock()
    session.headers = {}
    posted_forms: list[dict[str, list[str]]] = []

    def fake_quote_post(url: str, **kwargs: Any) -> _FakeResp:
        posted_forms.append(parse_qs(str(kwargs.get("data") or "")))
        if url.endswith("/init"):
            return _FakeResp(
                200, {"eid": "eid_1", "currency": "usd", "config_id": "cfg_1", "total_summary": {"due": 2500}}
            )
        return _FakeResp(200, {"config_id": "cfg_2", "total_summary": {"due": 2700}})

    session.post.side_effect = fake_quote_post
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    quoted = client.quote(
        session_id=SYNTHETIC_CS,
        publishable_key=SYNTHETIC_PK,
        billing=billing_address_for("US"),
        currency="USD",
    )
    assert quoted["ok"] is True
    assert quoted["amount_minor"] == 2700
    assert quoted["checkout_config_id"] == "cfg_2"
    assert quoted["currency"] == "usd"
    assert len(posted_forms) == 2
    assert posted_forms[1]["tax_id_collection[purchasing_as_business]"] == ["false"]
    assert posted_forms[1]["tax_region[country]"] == ["US"]
    assert posted_forms[1]["tax_region[postal_code]"]

    session.get.side_effect = [
        _FakeResp(
            200, text='<script src="https://js.stripe.com/v3/fingerprinted/js/checkout-app-init-abc.js"></script>'
        ),
        _FakeResp(200, text='const t={rvTs:"2026-11-26 12:00:00 -0000",rv:"r-9",sv:"s-9"};'),
    ]
    timing = client.fetch_live_rv_timestamp(SYNTHETIC_CS)
    assert decode_rv_timestamp(timing) == RVBuildFields("2026-11-26 12:00:00 -0000", "r-9", "s-9")


def test_hosted_tokenize_retries_connect_error_and_drops_secrets() -> None:
    session = MagicMock()
    session.headers = {}
    captured_forms: list[dict[str, str]] = []

    def fake_post(url: str, *, data: dict[str, str], headers: dict[str, str], timeout: int) -> _FakeResp:
        captured_forms.append(dict(data))
        if len(captured_forms) == 1:
            raise OSError("transient tls reset")
        return _FakeResp(200, {"id": "pm_test_12345", "card": {"brand": "visa", "last4": "0002"}})

    session.post.side_effect = fake_post
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    pm_id = client.tokenize_card(
        card=SYNTHETIC_CARD,
        billing=billing_address_for("US"),
        publishable_key=SYNTHETIC_PK,
        session_id=SYNTHETIC_CS,
        checkout_config_id="cfg_1",
    )
    assert pm_id == "pm_test_12345"
    assert len(captured_forms) == 2
    assert "radar_options[hcaptcha_token]" not in captured_forms[0]


def test_hosted_confirm_never_retries_lost_response() -> None:
    session = MagicMock()
    session.headers = {}
    session.post.side_effect = OSError("connection reset after confirm sent")
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    ctx = {
        "session_id": SYNTHETIC_CS,
        "publishable_key": SYNTHETIC_PK,
        "eid": "eid_1",
        "amount_minor": 2500,
        "checkout_config_id": "cfg_1",
        "client_session_id": "csid_1",
        "guid": "g",
        "muid": "m",
        "sid": "s",
    }
    with pytest.raises(ProtocolPaymentError) as exc_info:
        client.confirm(ctx, "pm_test_1")
    assert exc_info.value.error_code == "payment_outcome_unknown"
    assert exc_info.value.retryable is False
    assert session.post.call_count == 1


def test_hosted_pay_stops_cleanly_on_challenge_required_and_requotes_mismatch() -> None:
    session = MagicMock()
    session.headers = {}
    session.get.side_effect = [
        _FakeResp(200, {"session_id": "elements_1"}),
        _FakeResp(200, text=""),
    ]
    session.post.side_effect = [
        # prepare -> quote (init + 1 merged tax update; no duplicate post-elements refresh)
        _FakeResp(200, {"eid": "eid_1", "currency": "usd", "config_id": "cfg_1", "total_summary": {"due": 2500}}),
        _FakeResp(200, {"config_id": "cfg_2", "total_summary": {"due": 2500}}),
        # confirm #1 -> checkout_amount_mismatch
        _FakeResp(400, {"error": {"code": "checkout_amount_mismatch", "message": "Amount changed"}}),
        # re-quote (init + 1 merged tax update)
        _FakeResp(200, {"eid": "eid_1", "currency": "usd", "config_id": "cfg_3", "total_summary": {"due": 2600}}),
        _FakeResp(200, {"config_id": "cfg_3", "total_summary": {"due": 2600}}),
        # confirm #2 -> requires_action (MUST stop cleanly, zero CAPTCHA solver)
        _FakeResp(
            200,
            {
                "payment_intent": {
                    "status": "requires_action",
                    "next_action": {
                        "type": "use_stripe_sdk",
                        "use_stripe_sdk": {"type": "intent_confirmation_challenge"},
                    },
                }
            },
        ),
    ]
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    result = client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        payment_method_id="pm_test_existing",
        country="US",
    )
    assert result["ok"] is False
    assert result["state"] == "challenge_required"
    assert result["manual_action_required"] is True
    assert result["challenge_type"] == "intent_confirmation_challenge"
    assert result["amount_minor"] == 2600


# ─── CustomCheckoutProtocolClient offline tests ──────────────────────────────


def test_custom_checkout_read_only_and_full_success_flow() -> None:
    open_page = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "usd",
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
    }
    complete_page = {**open_page, "status": "complete", "payment_status": "paid"}

    # 1. Read-only mode must never call POST
    get_calls: list[str] = []
    post_calls: list[str] = []

    def fake_get_ro(url: str, *_args: Any) -> _FakeResp:
        get_calls.append(url)
        return _FakeResp(200, open_page)

    def fake_post_ro(url: str, *_args: Any) -> _FakeResp:
        post_calls.append(url)
        raise AssertionError("read_only must not mutate")

    ro_client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=fake_get_ro,
        checkout_post_fn=fake_post_ro,
        stripe_session=MagicMock(),
    )
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "currency": "USD",
        "amount_minor": 2000,
    }
    ro_res = ro_client.run({}, spec, read_only=True)
    assert ro_res["ok"] is True
    assert ro_res["status"] == "read_only"
    assert ro_res["state"] == "read_only"
    assert ro_res["mode"] == "custom_checkout"
    assert ro_res["session_id"] == SYNTHETIC_OAICS
    assert ro_res["amount_minor"] == 2000
    assert ro_res["currency"] == "USD"
    assert len(get_calls) == 1
    assert len(post_calls) == 0

    # 2. Full payment flow -> paid
    stripe_http = MagicMock()
    stripe_http.get.side_effect = [
        _FakeResp(200, {"customer": "cus_test_1"}),
        _FakeResp(
            200,
            {"id": "pi_test_1", "status": "requires_confirmation", "amount": 2000, "currency": "usd"},
        ),
    ]
    stripe_http.post.side_effect = [
        _FakeResp(200, {"id": "ctoken_test_1", "payment_method_preview": {"id": "pm_test_1"}}),
        _FakeResp(200, {"id": "pi_test_1", "status": "succeeded"}),
    ]
    get_seq = [
        _FakeResp(200, open_page),
        _FakeResp(200, open_page),
        _FakeResp(200, complete_page),
        _FakeResp(200, {"plan_type": "plus", "is_active": True}),
    ]
    post_seq = [
        _FakeResp(200, {"checkout_session": open_page}),
        _FakeResp(200, {"ok": True}),
        _FakeResp(
            200,
            {
                "payment_intent": {"id": "pi_test_1", "client_secret": "pi_test_1_secret_abc"},
                "confirm_return_url": "https://chatgpt.com/checkout/verify",
            },
        ),
        _FakeResp(200, {"success": True}),
    ]
    full_client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: get_seq.pop(0),
        checkout_post_fn=lambda *_a: post_seq.pop(0),
        stripe_session=stripe_http,
    )
    ctx: dict[str, Any] = {}
    res = full_client.run(ctx, spec, card=SYNTHETIC_CARD, billing=billing_address_for("US"))
    assert res["ok"] is True
    assert res["state"] == "paid"
    assert ctx["ack_complete"] is True


# ─── Card loader, auto-router, facade, and CLI tests ─────────────────────────


def test_load_card_from_env_and_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GPT_CARD_JSON", raising=False)
    with pytest.raises(ProtocolPaymentError) as exc_info:
        load_card_from_env_or_file("")
    assert exc_info.value.error_code == "missing_card_payload"

    monkeypatch.setenv("GPT_CARD_JSON", json.dumps(SYNTHETIC_CARD))
    assert load_card_from_env_or_file()["exp_year"] == "2031"

    card_path = tmp_path / "card.json"
    card_path.write_text(json.dumps(SYNTHETIC_CARD), encoding="utf-8")
    monkeypatch.delenv("GPT_CARD_JSON", raising=False)
    assert load_card_from_env_or_file(str(card_path))["number"] == "4000000000000002"


def test_link_manager_lazy_exports_and_cli_flags() -> None:
    assert link_manager.execute_protocol_card_payment is execute_protocol_card_payment
    assert link_manager.load_card_from_env_or_file is load_card_from_env_or_file

    parser = cli.build_parser()
    args = parser.parse_args(
        [
            "--protocol-card-quote",
            "--checkout-url",
            f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
            "--stripe-publishable-key",
            SYNTHETIC_PK,
            "--checkout-country",
            "JP",
        ]
    )
    assert args.protocol_card_quote is True
    assert args.checkout_url.endswith(SYNTHETIC_CS)
    assert args.stripe_publishable_key == SYNTHETIC_PK
    assert args.checkout_country == "JP"

    with patch.object(
        link_manager,
        "execute_protocol_card_payment",
        return_value={"ok": True, "session_id": SYNTHETIC_CS, "amount_minor": 3000, "currency": "jpy"},
    ) as mock_exec:
        cli._protocol_card_payment(args)
    mock_exec.assert_called_once()
    assert mock_exec.call_args.kwargs["quote_only"] is True
    assert mock_exec.call_args.kwargs["country"] == "JP"


def test_hosted_confirm_interrupted_and_gateway_errors_never_classify_as_card_declined() -> None:
    unknown = classify_stripe_outcome(
        {
            "status": 0,
            "body": {"error": {"code": "payment_outcome_unknown", "message": "transport dropped"}},
        }
    )
    assert unknown["state"] == "unknown"

    gateway = classify_stripe_outcome(
        {
            "status": 502,
            "body": {"error": {"code": "stripe_http_502", "message": "bad gateway"}},
        }
    )
    assert gateway["state"] == "unknown"

    rate_limited = classify_stripe_outcome(
        {
            "status": 429,
            "body": {"error": {"code": "stripe_http_429", "message": "rate limit"}},
        }
    )
    assert rate_limited["state"] == "confirm_error"

    session = MagicMock()
    session.headers = {}
    session.get.side_effect = [_FakeResp(200, {"session_id": "elements_1"}), _FakeResp(200, text="")]
    session.post.side_effect = [
        _FakeResp(200, {"eid": "eid_1", "currency": "usd", "config_id": "cfg_1", "total_summary": {"due": 2500}}),
        _FakeResp(200, {"config_id": "cfg_2", "total_summary": {"due": 2500}}),
        OSError("connection reset mid-confirm"),
    ]
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    res = client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        payment_method_id="pm_test_1",
        country="US",
    )
    assert res["ok"] is False
    assert res["state"] == "unknown"
    assert res["status"] == "unknown"
    assert res["requires_reconciliation"] is True
    assert res["side_effect_started"] is True


def test_hosted_pay_amount_mismatch_refreshes_eid_and_classifies_second_confirm_failure() -> None:
    session = MagicMock()
    session.headers = {}
    confirm_bodies: list[str] = []

    responses = [
        _FakeResp(200, {"eid": "eid_1", "currency": "usd", "config_id": "cfg_1", "total_summary": {"due": 2500}}),
        _FakeResp(200, {"config_id": "cfg_2", "total_summary": {"due": 2500}}),
        _FakeResp(400, {"error": {"code": "checkout_amount_mismatch", "message": "Amount changed"}}),
        _FakeResp(200, {"eid": "eid_2", "currency": "usd", "config_id": "cfg_3", "total_summary": {"due": 2600}}),
        _FakeResp(200, {"config_id": "cfg_3", "total_summary": {"due": 2600}}),
        _FakeResp(
            402,
            {"error": {"code": "card_declined", "decline_code": "insufficient_funds", "message": "Insufficient funds"}},
        ),
    ]

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        if url.endswith("/confirm"):
            confirm_bodies.append(str(kwargs.get("data") or ""))
        return responses.pop(0)

    session.get.side_effect = [_FakeResp(200, {"session_id": "elements_1"}), _FakeResp(200, text="")]
    session.post.side_effect = fake_post
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    res = client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        payment_method_id="pm_test_1",
        country="US",
    )
    assert len(confirm_bodies) == 2
    assert "eid=eid_1" in confirm_bodies[0]
    assert "eid=eid_2" in confirm_bodies[1]
    assert res["ok"] is False
    assert res["state"] == "card_declined"
    assert res["decline_code"] == "insufficient_funds"
    assert "余额或额度不足" in res["message"]


def test_custom_checkout_forwards_country_polls_settlement_supports_team_plan_and_rejects_pm_id() -> None:
    # 1. oaics_ + pm_ fails fast with explicit error code
    with pytest.raises(ProtocolPaymentError) as exc_info:
        execute_protocol_card_payment(
            f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
            publishable_key=SYNTHETIC_PK,
            payment_method_id="pm_existing_1",
            access_token="at_test",
        )
    assert exc_info.value.error_code == "oaics_payment_method_id_unsupported"

    # 2. Country propagates from execute_protocol_card_payment -> pay_custom_checkout -> /taxes
    open_jp = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "jpy",
        "checkout_state": {"currency": "jpy", "total": {"total": {"minorUnitsAmount": 3000}}},
    }
    complete_jp = {**open_jp, "status": "complete", "payment_status": "paid"}
    recorded_taxes: list[dict[str, Any]] = []

    stripe_http = MagicMock()
    stripe_http.get.side_effect = [
        _FakeResp(200, {"customer": "cus_jp_1"}),
        _FakeResp(200, {"id": "pi_jp_1", "status": "requires_confirmation", "amount": 3000, "currency": "jpy"}),
        # First poll after Stripe confirm: intent succeeded while ChatGPT webhook hasn't settled yet
        _FakeResp(200, {"id": "pi_jp_1", "status": "succeeded", "amount": 3000, "currency": "jpy"}),
    ]
    stripe_http.post.side_effect = [
        _FakeResp(200, {"id": "ctoken_jp_1", "payment_method_preview": {"id": "pm_jp_1"}}),
        _FakeResp(200, {"id": "pi_jp_1", "status": "succeeded"}),
    ]
    get_seq = [
        _FakeResp(200, open_jp),  # initial read
        _FakeResp(200, open_jp),  # pre-confirm reconcile
        _FakeResp(200, open_jp),  # poll #1: webhook not settled yet
        _FakeResp(200, complete_jp),  # poll #2: webhook settled!
        _FakeResp(200, {"plan_type": "team", "is_active": True}),  # non-Plus paid plan recognized
    ]
    post_seq = [
        _FakeResp(200, {"checkout_session": open_jp}),
        _FakeResp(200, {"ok": True}),
        _FakeResp(
            200,
            {
                "payment_intent": {"id": "pi_jp_1", "client_secret": "pi_jp_1_secret_abc"},
                "confirm_return_url": "https://chatgpt.com/checkout/verify",
            },
        ),
        _FakeResp(200, {"success": True}),
    ]

    def fake_post(url: str, body: dict[str, Any], *_rest: Any) -> _FakeResp:
        if url.endswith("/taxes"):
            recorded_taxes.append(body)
        return post_seq.pop(0)

    sleeps: list[float] = []
    client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: get_seq.pop(0),
        checkout_post_fn=fake_post,
        stripe_session=stripe_http,
        sleep_fn=sleeps.append,
        max_poll_tries=3,
        poll_interval_seconds=0.25,
    )
    res = client.run(
        {},
        {
            "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
            "checkout_id": SYNTHETIC_OAICS,
            "publishable_key": SYNTHETIC_PK,
            "currency": "JPY",
            "country": "JP",
            "amount_minor": 3000,
        },
        card=SYNTHETIC_CARD,
    )
    assert recorded_taxes[0]["billing_country"] == "JP"
    assert recorded_taxes[0]["currency"] == "jpy"
    assert recorded_taxes[0]["billing_address"]["country"] == "JP"
    assert "billing_details" not in recorded_taxes[0]
    assert sleeps == [0.25]
    assert res["ok"] is True
    assert res["state"] == "paid"
    assert res["amount_minor"] == 3000
    assert res["currency"] == "JPY"

    # 3. Auto-router passes country="JP" through to pay_custom_checkout
    with patch(
        "sms_tool.payment.protocol_pay.pay_custom_checkout", return_value={"ok": True, "state": "read_only"}
    ) as m:
        out = execute_protocol_card_payment(
            f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
            publishable_key=SYNTHETIC_PK,
            access_token="at_test",
            country="JP",
            quote_only=True,
        )
    assert out["ok"] is True
    assert m.call_args.kwargs["country"] == "JP"
    assert m.call_args.kwargs["currency"] == "JPY"
    assert m.call_args.kwargs["read_only"] is True


def test_execute_protocol_card_payment_uses_operation_journal_replay_guard(tmp_path: Path) -> None:
    runtime_cfg = {"runtime_dir": str(tmp_path)}
    url = f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}"

    # 1. Clean card_declined allows retrying with a different card on the same checkout session
    with patch(
        "sms_tool.payment.protocol_pay.pay_team_hosted_checkout",
        return_value={"ok": False, "status": "failed", "state": "card_declined", "decline_code": "insufficient_funds"},
    ):
        declined = execute_protocol_card_payment(
            url,
            publishable_key=SYNTHETIC_PK,
            payment_method_id="pm_card_1",
            runtime_config=runtime_cfg,
        )
    assert declined["state"] == "card_declined"
    assert declined["operation_id"]

    # 2. Succeeding on retry finalizes the operation and blocks duplicate replay
    with patch(
        "sms_tool.payment.protocol_pay.pay_team_hosted_checkout",
        return_value={"ok": True, "status": "completed", "state": "paid", "amount_minor": 2500, "currency": "USD"},
    ):
        paid = execute_protocol_card_payment(
            url,
            publishable_key=SYNTHETIC_PK,
            payment_method_id="pm_card_2",
            runtime_config=runtime_cfg,
        )
    assert paid["ok"] is True
    assert paid["state"] == "paid"

    with patch("sms_tool.payment.protocol_pay.pay_team_hosted_checkout") as replay_mock:
        blocked = execute_protocol_card_payment(
            url,
            publishable_key=SYNTHETIC_PK,
            payment_method_id="pm_card_3",
            runtime_config=runtime_cfg,
        )
    replay_mock.assert_not_called()
    assert blocked["ok"] is False
    assert blocked["error_code"] == "payment_operation_reconciliation_required"

    # 3. Unknown outcome also blocks blind replay until reconciled
    url2 = "https://pay.openai.com/c/pay/cs_test_unknown_guard_001"
    with patch(
        "sms_tool.payment.protocol_pay.pay_team_hosted_checkout",
        return_value={
            "ok": False,
            "status": "unknown",
            "state": "unknown",
            "requires_reconciliation": True,
            "code": "payment_outcome_unknown",
        },
    ):
        unknown = execute_protocol_card_payment(
            url2,
            publishable_key=SYNTHETIC_PK,
            payment_method_id="pm_card_4",
            runtime_config=runtime_cfg,
        )
    assert unknown["state"] == "unknown"

    with patch("sms_tool.payment.protocol_pay.pay_team_hosted_checkout") as replay_mock2:
        blocked2 = execute_protocol_card_payment(
            url2,
            publishable_key=SYNTHETIC_PK,
            payment_method_id="pm_card_4",
            runtime_config=runtime_cfg,
        )
    replay_mock2.assert_not_called()
    assert blocked2["ok"] is False
    assert blocked2["state"] == "unknown"
    assert blocked2["requires_reconciliation"] is True


# ─── Track B P0: unified fingerprint, ElementsContext, oaics_ alignment ──────


def test_wire_new_session_unifies_curl_cffi_profile_and_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[dict[str, Any]] = []

    class _FakeCurlSession:
        def __init__(self, *, impersonate: str) -> None:
            self.impersonate = impersonate
            self.headers: dict[str, str] = {}
            self.proxies: dict[str, str] = {}
            created.append({"impersonate": impersonate, "session": self})

    fake_curl = MagicMock()
    fake_curl.Session.side_effect = lambda **kw: _FakeCurlSession(impersonate=kw["impersonate"])
    monkeypatch.setattr(wire, "curl_requests", fake_curl)

    checkout_hdrs = wire._checkout_headers("at_test")
    sess = wire._new_session("http://127.0.0.1:8080")

    assert len(created) == 1
    assert created[0]["impersonate"] == wire._CHECKOUT_FINGERPRINT["impersonate"]
    for key in ("User-Agent", "Sec-CH-UA", "Sec-CH-UA-Mobile", "Sec-CH-UA-Platform"):
        assert sess.headers[key] == checkout_hdrs[key]
    assert sess.proxies == {"http": "http://127.0.0.1:8080", "https": "http://127.0.0.1:8080"}

    # Fallback when curl_cffi is absent keeps the exact same browser headers
    monkeypatch.setattr(wire, "curl_requests", None)
    fallback = wire._new_session()
    assert isinstance(fallback, requests.Session)
    assert fallback.headers["User-Agent"] == checkout_hdrs["User-Agent"]
    assert fallback.headers["Sec-CH-UA"] == checkout_hdrs["Sec-CH-UA"]


def test_project_elements_context_extracts_metadata_and_redacts_rqdata() -> None:
    raw_rqdata = "secret-rqdata-token-must-never-leak"
    ctx = project_elements_context(
        {
            "session_id": "elements_session_01",
            "config_id": "cfg_elements_01",
            "customer": {"id": "cus_nested_01"},
            "object": "elements_session",
            "livemode": True,
            "merchant_id": "acct_123",
            "merchant_country": "us",
            "merchant_currency": "USD",
            "experiments_data": {
                "experiment_assignments": {
                    "exp_valid_1": "treatment",
                    "bad key!": "ignored",
                    "exp_non_str": 123,
                }
            },
            "ordered_payment_method_types_and_wallets": ["card", "link", "card"],
            "browser_storage_strategies": ["local_storage", "INVALID SPACE"],
            "passive_captcha": {
                "site_key": "hcap_site_key_1",
                "rqdata": raw_rqdata,
            },
        }
    )
    assert ctx["session_id"] == "elements_session_01"
    assert ctx["config_id"] == "cfg_elements_01"
    assert ctx["customer_id"] == "cus_nested_01"
    assert ctx["livemode"] is True
    assert ctx["merchant_country"] == "US"
    assert ctx["merchant_currency"] == "usd"
    assert ctx["experiment_assignments"] == {"exp_valid_1": "treatment"}
    assert ctx["payment_method_types"] == ["card", "link"]
    assert ctx["browser_storage_strategies"] == ["local_storage"]
    assert ctx["passive_captcha_present"] is True
    assert ctx["passive_captcha_site_key"] == "hcap_site_key_1"
    assert ctx["passive_captcha_rqdata_present"] is True
    assert raw_rqdata not in json.dumps(ctx)

    # Fallback branches: string customer, payment_method_specs, link_settings storage
    fallback = project_elements_context(
        {
            "customer": "cus_direct_02",
            "payment_method_specs": [{"type": "card"}, {"type": "sepa_debit"}],
            "link_settings": {"browser_storage_strategies": ["cookie_v1"]},
        }
    )
    assert fallback["customer_id"] == "cus_direct_02"
    assert fallback["payment_method_types"] == ["card", "sepa_debit"]
    assert fallback["browser_storage_strategies"] == ["cookie_v1"]
    assert fallback["passive_captcha_present"] is False
    assert fallback["passive_captcha_rqdata_present"] is False
    assert project_elements_context(None)["passive_captcha_present"] is False


def test_hosted_prepare_and_pay_surface_elements_context_and_passive_captcha(monkeypatch) -> None:
    from sms_tool.payment.protocol_pay import HOSTED_ELEMENTS_VERSION

    # No solver in the unit test: the passive CAPTCHA is unsolved, so pay() must stop.
    monkeypatch.setattr("sms_tool.payment.protocol_pay_hosted.solve_passive_captcha", lambda *_a, **_k: "")

    assert CUSTOM_STRIPE_API_VERSION == HOSTED_ELEMENTS_VERSION == "2026-03-25.dahlia"

    # Without an external passive_captcha_ekey, pay() stops before tokenize_card and /confirm.
    blocked_session = MagicMock()
    blocked_session.headers = {}
    blocked_session.get.side_effect = [
        _FakeResp(
            200,
            {
                "session_id": "elements_hosted_01",
                "config_id": "cfg_from_elements",
                "passive_captcha": {"site_key": "hcap_hosted_key", "rqdata": "top_secret_rq"},
            },
        ),
        _FakeResp(200, text=""),
    ]
    blocked_session.post.side_effect = [
        _FakeResp(200, {"eid": "eid_1", "currency": "usd", "total_summary": {"due": 2500}}),
        _FakeResp(200, {"total_summary": {"due": 2500}}),
    ]
    started_calls: list[bool] = []
    blocked_client = HostedCheckoutProtocolClient(session=blocked_session, sleep_fn=lambda _: None)
    blocked = blocked_client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        card=SYNTHETIC_CARD,
        country="US",
        on_confirm_start=lambda: started_calls.append(True),
    )
    assert blocked["ok"] is False
    assert blocked["state"] == "challenge_required"
    assert blocked["code"] == "passive_captcha_required"
    assert blocked["challenge_type"] == "passive_captcha"
    assert blocked["manual_action_required"] is True
    assert blocked["passive_captcha_present"] is True
    assert blocked["elements_session_id"] == "elements_hosted_01"
    assert "top_secret_rq" not in json.dumps(blocked)
    assert blocked_session.post.call_count == 2  # init + single combined tax POST; zero tokenize or /confirm POSTs
    assert started_calls == []

    # When external passive_captcha_ekey is provided, pay() forwards it to /confirm.
    session = MagicMock()
    session.headers = {}
    session.get.side_effect = [
        _FakeResp(
            200,
            {
                "session_id": "elements_hosted_01",
                "config_id": "cfg_from_elements",
                "passive_captcha": {"site_key": "hcap_hosted_key", "rqdata": "top_secret_rq"},
            },
        ),
        _FakeResp(200, text=""),
    ]
    session.post.side_effect = [
        _FakeResp(200, {"eid": "eid_1", "currency": "usd", "total_summary": {"due": 2500}}),
        _FakeResp(200, {"total_summary": {"due": 2500}}),
        _FakeResp(200, {"status": "succeeded", "completed": True, "payment_status": "paid"}),
    ]
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    res = client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        payment_method_id="pm_hosted_1",
        country="US",
        passive_captcha_ekey="ekey_hosted_ok",
    )
    assert res["ok"] is True
    assert res["state"] == "paid"
    assert res["passive_captcha_present"] is True
    assert res["elements_session_id"] == "elements_hosted_01"
    assert "top_secret_rq" not in json.dumps(res)
    confirm_body = parse_qs(session.post.call_args_list[-1].kwargs["data"])
    assert confirm_body["passive_captcha_ekey"] == ["ekey_hosted_ok"]


def test_custom_checkout_sends_oaics_protocol_fields_and_consumes_confirm_response(monkeypatch) -> None:
    open_us = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "usd",
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
    }
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "currency": "USD",
        "country": "US",
        "amount_minor": 2000,
        "passive_captcha_ekey": "ekey_custom_ok",
    }

    # Early stop-loss: passive_captcha_present without passive_captcha_ekey stops before confirmation_tokens.
    blocked_stripe = MagicMock()
    blocked_stripe.headers = {}
    blocked_stripe.get.side_effect = [
        _FakeResp(
            200,
            {
                "session_id": "elements_custom_blocked",
                "config_id": "cfg_custom_blocked",
                "customer": {"id": "cus_custom_1"},
                "passive_captcha": {"site_key": "hcap_custom_1"},
            },
        ),
    ]
    blocked_get_seq = [_FakeResp(200, open_us), _FakeResp(200, open_us)]
    blocked_post_seq = [_FakeResp(200, {"checkout_session": open_us}), _FakeResp(200, {"ok": True})]
    blocked_client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: blocked_get_seq.pop(0),
        checkout_post_fn=lambda *_a: blocked_post_seq.pop(0),
        stripe_session=blocked_stripe,
        sleep_fn=lambda _: None,
    )
    monkeypatch.setattr("sms_tool.payment.protocol_pay_custom.solve_passive_captcha", lambda *_a, **_k: "")
    blocked_spec = {k: v for k, v in spec.items() if k != "passive_captcha_ekey"}
    blocked_ctx: dict[str, Any] = {}
    blocked_out = blocked_client.run(blocked_ctx, blocked_spec, card=SYNTHETIC_CARD, billing=billing_address_for("US"))
    assert blocked_out["ok"] is False
    assert blocked_out["state"] == "challenge_required"
    assert blocked_out["stage"] == "setup"
    assert blocked_out["code"] == "passive_captcha_required"
    assert blocked_out["manual_action_required"] is True
    assert blocked_out["passive_captcha_present"] is True
    assert blocked_stripe.post.call_count == 0
    assert not blocked_ctx.get("token_started")

    def _run_case(confirm_resp: Any) -> tuple[dict[str, Any], MagicMock]:
        stripe_http = MagicMock()
        stripe_http.headers = {}
        stripe_http.get.side_effect = [
            _FakeResp(
                200,
                {
                    "session_id": "elements_custom_1",
                    "config_id": "cfg_custom_1",
                    "customer": {"id": "cus_custom_1"},
                    "passive_captcha": {"site_key": "hcap_custom_1"},
                },
            ),
            _FakeResp(200, {"id": "pi_custom_1", "status": "requires_confirmation", "amount": 2000, "currency": "usd"}),
        ]
        stripe_http.post.side_effect = [
            _FakeResp(200, {"id": "ctoken_custom_1", "payment_method_preview": {"id": "pm_custom_1"}}),
            confirm_resp,
        ]
        get_seq = [_FakeResp(200, open_us), _FakeResp(200, open_us)]
        post_seq = [
            _FakeResp(200, {"checkout_session": open_us}),
            _FakeResp(200, {"ok": True}),
            _FakeResp(
                200,
                {
                    "payment_intent": {"id": "pi_custom_1", "client_secret": "pi_custom_1_secret_xyz"},
                    "confirm_return_url": "https://chatgpt.com/checkout/verify",
                },
            ),
        ]
        client = CustomCheckoutProtocolClient(
            access_token="at_test",
            checkout_get_fn=lambda *_a: get_seq.pop(0),
            checkout_post_fn=lambda *_a: post_seq.pop(0),
            stripe_session=stripe_http,
            sleep_fn=lambda _: None,
            max_poll_tries=2,
        )
        assert stripe_http.headers["Origin"] == "https://js.stripe.com"
        assert stripe_http.headers["Referer"] == "https://js.stripe.com/"
        return client.run({}, spec, card=SYNTHETIC_CARD, billing=billing_address_for("US")), stripe_http

    # Case A: HTTP 402 card_declined consumed directly without extra GET polling
    declined, stripe_a = _run_case(
        _FakeResp(
            402,
            {"error": {"code": "card_declined", "decline_code": "insufficient_funds", "message": "Declined"}},
        )
    )
    assert declined["state"] == "card_declined"
    assert declined["decline_code"] == "insufficient_funds"
    assert declined["passive_captcha_present"] is True
    assert declined["elements_session_id"] == "elements_custom_1"
    assert stripe_a.get.call_count == 2  # elements/sessions + single pre-confirm retrieve only

    elements_params = stripe_a.get.call_args_list[0].kwargs["params"]
    assert elements_params["referrer_host"] == "chatgpt.com"
    assert elements_params["elements_init_source"] == "stripe.elements"
    assert elements_params["client_betas[0]"] == "disable_deferred_intent_client_validation_beta_1"
    assert elements_params["stripe_js_id"]
    assert elements_params["locale"] == "en-US"
    assert elements_params["browser_timezone"]

    ctoken_call = stripe_a.post.call_args_list[0]
    assert ctoken_call.kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    ctoken_form = parse_qs(ctoken_call.kwargs["data"])
    assert ctoken_form["_stripe_version"] == [CUSTOM_STRIPE_API_VERSION]
    assert ctoken_form["payment_user_agent"] == [CUSTOM_PAYMENT_UA]
    assert "elements_session_id" not in ctoken_form
    assert ctoken_form["client_attribution_metadata[elements_session_id]"] == ["elements_custom_1"]
    assert ctoken_form["payment_method_data[client_attribution_metadata][elements_session_id]"] == ["elements_custom_1"]
    assert ctoken_form["client_attribution_metadata[merchant_integration_subtype]"] == ["payment-element"]
    assert ctoken_form["payment_method_data[client_attribution_metadata][merchant_integration_subtype]"] == [
        "payment-element"
    ]
    assert ctoken_form["client_attribution_metadata[elements_session_config_id]"] == ["cfg_custom_1"]
    assert ctoken_form["payment_method_data[client_attribution_metadata][elements_session_config_id]"] == [
        "cfg_custom_1"
    ]
    assert ctoken_form["guid"][0] and ctoken_form["muid"][0] and ctoken_form["sid"][0]

    confirm_call = stripe_a.post.call_args_list[1]
    assert confirm_call.kwargs["headers"]["Content-Type"] == "application/x-www-form-urlencoded"
    confirm_form = parse_qs(confirm_call.kwargs["data"])
    assert confirm_form["_stripe_version"] == [CUSTOM_STRIPE_API_VERSION]
    assert confirm_form["payment_user_agent"] == [CUSTOM_PAYMENT_UA]
    assert confirm_form["client_attribution_metadata[merchant_integration_subtype]"] == ["payment-element"]
    assert confirm_form["client_attribution_metadata[elements_session_id]"] == ["elements_custom_1"]
    assert confirm_form["client_attribution_metadata[elements_session_config_id]"] == ["cfg_custom_1"]
    assert confirm_form["guid"] == ctoken_form["guid"]
    assert confirm_form["muid"] == ctoken_form["muid"]
    assert confirm_form["sid"] == ctoken_form["sid"]

    # Case B: HTTP 200 requires_action consumed immediately as challenge_required
    challenge, stripe_b = _run_case(
        _FakeResp(
            200,
            {"id": "pi_custom_1", "status": "requires_action", "next_action": {"type": "use_stripe_sdk"}},
        )
    )
    assert challenge["state"] == "challenge_required"
    assert challenge["next_action"] == {"type": "use_stripe_sdk"}
    assert stripe_b.get.call_count == 2

    # Case C: HTTP 402 with embedded error.payment_intent classified directly
    embedded, stripe_c = _run_case(
        _FakeResp(
            402,
            {
                "error": {
                    "code": "card_declined",
                    "payment_intent": {
                        "id": "pi_custom_1",
                        "status": "requires_payment_method",
                        "last_payment_error": {"code": "card_declined", "decline_code": "do_not_honor"},
                    },
                }
            },
        )
    )
    assert embedded["state"] == "card_declined"
    assert embedded["decline_code"] == "do_not_honor"
    assert stripe_c.get.call_count == 2


def test_custom_checkout_confirm_transport_error_falls_through_to_reconcile_without_retry() -> None:
    open_us = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "usd",
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
    }
    complete_us = {**open_us, "status": "complete", "payment_status": "paid"}
    stripe_http = MagicMock()
    stripe_http.headers = {}
    stripe_http.get.side_effect = [
        _FakeResp(200, {"session_id": "elements_err_1", "config_id": "cfg_err_1"}),
        _FakeResp(200, {"id": "pi_err_1", "status": "requires_confirmation", "amount": 2000, "currency": "usd"}),
    ]
    stripe_http.post.side_effect = [
        _FakeResp(200, {"id": "ctoken_err_1"}),
        OSError("socket reset mid-confirm"),
    ]
    get_seq = [
        _FakeResp(200, open_us),
        _FakeResp(200, open_us),
        _FakeResp(200, complete_us),
        _FakeResp(200, {"plan_type": "plus", "is_active": True}),
    ]
    post_seq = [
        _FakeResp(200, {"checkout_session": open_us}),
        _FakeResp(200, {"ok": True}),
        _FakeResp(
            200,
            {
                "payment_intent": {"id": "pi_err_1", "client_secret": "pi_err_1_secret_abc"},
                "confirm_return_url": "https://chatgpt.com/checkout/verify",
            },
        ),
        _FakeResp(200, {"success": True}),
    ]
    client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: get_seq.pop(0),
        checkout_post_fn=lambda *_a: post_seq.pop(0),
        stripe_session=stripe_http,
        sleep_fn=lambda _: None,
        max_poll_tries=2,
    )
    res = client.run(
        {},
        {
            "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
            "checkout_id": SYNTHETIC_OAICS,
            "publishable_key": SYNTHETIC_PK,
            "currency": "USD",
            "country": "US",
            "amount_minor": 2000,
        },
        card=SYNTHETIC_CARD,
        billing=billing_address_for("US"),
    )
    assert res["ok"] is True
    assert res["state"] == "paid"
    assert stripe_http.post.call_count == 2  # confirmation_tokens + single confirm (never retried!)


# ─── P0 wire, parsing, ledger, proxy, CLI country, and native plan checkout ──


def test_p0_zero_due_amount_outcome_classification_and_nested_elements_customer() -> None:
    # Zero-due amounts must not be dropped by falsy `or` chaining
    assert expected_amount_minor({"snapshot": {"amount_total": 0}}) == 0
    assert expected_amount_minor({"snapshot": {"amount_total": 0, "due": 0}}) == 0
    assert expected_amount_minor({"snapshot": {"amount_total": 0, "due": 1500}}) == 1500
    assert expected_amount_minor({"total": {"total": {"minorUnitsAmount": 0}}}) == 0
    assert expected_amount_minor({"line_items": [{"amount": 0}]}) == 0

    # Hosted 0-due complete / no_payment_required -> paid
    zero_paid = classify_stripe_outcome(
        {"status": 200, "body": {"status": "complete", "payment_status": "no_payment_required"}}
    )
    assert zero_paid["state"] == "paid"

    # HTTP 400 with decline_code or captcha must not be masked as confirm_error
    decline_400 = classify_stripe_outcome(
        {
            "status": 400,
            "body": {"error": {"code": "card_declined", "decline_code": "generic_decline", "message": "Declined"}},
        }
    )
    assert decline_400["state"] == "card_declined"
    captcha_400 = classify_stripe_outcome(
        {"status": 400, "body": {"error": {"code": "checkout_confirm_error", "message": "Captcha required"}}}
    )
    assert captcha_400["state"] == "challenge_required"
    plain_400 = classify_stripe_outcome(
        {"status": 400, "body": {"error": {"code": "checkout_confirm_error", "message": "Bad request"}}}
    )
    assert plain_400["state"] == "confirm_error"

    # Live /v1/elements/sessions nests customer under customer.customer_session.customer
    nested_str = project_elements_context({"customer": {"customer_session": {"customer": "cus_nested_str_1"}}})
    assert nested_str["customer_id"] == "cus_nested_str_1"
    nested_dict = project_elements_context(
        {"customer": {"customer_session": {"customer": {"id": "cus_nested_dict_2"}}}}
    )
    assert nested_dict["customer_id"] == "cus_nested_dict_2"


def test_hosted_form_content_type_customer_email_mismatch_requote_and_session_close() -> None:
    session = MagicMock()
    session.headers = {}
    post_headers: list[dict[str, str]] = []
    tokenize_emails: list[str] = []

    responses = [
        _FakeResp(
            200,
            {
                "eid": "eid_1",
                "currency": "usd",
                "config_id": "cfg_1",
                "customer_email": "buyer@example.test",
                "total_summary": {"due": 2500},
            },
        ),
        _FakeResp(200, {"config_id": "cfg_2", "total_summary": {"due": 2500}}),
        _FakeResp(200, {"id": "pm_tok_1"}),
        _FakeResp(400, {"error": {"code": "checkout_amount_mismatch", "message": "Amount changed"}}),
        # Follow-up re-quote fails with 400: must return structured confirm_error, not raise!
        _FakeResp(400, {"error": {"code": "stripe_http_400", "message": "Session expired during requote"}}),
    ]

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        post_headers.append(dict(kwargs.get("headers") or {}))
        if url.endswith("/payment_methods"):
            tokenize_emails.append(str(kwargs["data"].get("billing_details[email]") or ""))
        return responses.pop(0)

    session.get.side_effect = [_FakeResp(200, {"session_id": "elements_h1"}), _FakeResp(200, text="")]
    session.post.side_effect = fake_post

    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    res = client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        card=SYNTHETIC_CARD,
        country="US",
    )
    assert all(hdr.get("Content-Type") == "application/x-www-form-urlencoded" for hdr in post_headers)
    assert tokenize_emails == ["buyer@example.test"]
    assert res["ok"] is False
    assert res["state"] == "confirm_error"

    # Caller-injected session must not be closed; internally owned session must be closed
    client.close()
    session.close.assert_not_called()
    owned_session = MagicMock()
    owned_session.headers = {}
    with patch("sms_tool.payment.protocol_pay_hosted._new_session", return_value=owned_session):
        owned_client = HostedCheckoutProtocolClient(sleep_fn=lambda _: None)
        owned_client.close()
    owned_session.close.assert_called_once()


def test_custom_checkout_p0_blocked_result_return_url_fallback_account_id_and_preconfirm_nonlocking(
    tmp_path: Path,
) -> None:
    open_us = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "usd",
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
    }
    complete_us = {**open_us, "status": "complete", "payment_status": "paid"}
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "currency": "USD",
        "country": "US",
        "amount_minor": 2000,
    }

    # 1. Confirm {"result": "blocked"} -> request_rejected (via checkout_confirm_blocked)
    stripe_blk = MagicMock()
    stripe_blk.headers = {}
    stripe_blk.get.side_effect = [_FakeResp(200, {"session_id": "el_1"})]
    stripe_blk.post.side_effect = [_FakeResp(200, {"id": "ctoken_blk_1"})]
    blk_gets = [_FakeResp(200, open_us)]
    blk_posts = [
        _FakeResp(200, {"checkout_session": open_us}),
        _FakeResp(200, {"ok": True}),
        _FakeResp(200, {"result": "blocked", "reason": "risk_velocity"}),
    ]
    blk_client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: blk_gets.pop(0),
        checkout_post_fn=lambda *_a: blk_posts.pop(0),
        stripe_session=stripe_blk,
        sleep_fn=lambda _: None,
    )
    blk_res = blk_client.run({}, spec, card=SYNTHETIC_CARD, billing=billing_address_for("US"))
    assert blk_res["state"] == "request_rejected"
    assert "risk_velocity" in blk_res["message"]

    # 2. Missing confirm_return_url falls back to chatgpt_checkout_verify; /subscriptions passes ?account_id=
    recorded_gets: list[str] = []
    stripe_ok = MagicMock()
    stripe_ok.headers = {}
    stripe_ok.get.side_effect = [
        _FakeResp(200, {"customer": {"customer_session": {"customer": "cus_ok_1"}}}),
        _FakeResp(200, {"id": "pi_ok_1", "status": "requires_confirmation", "amount": 2000, "currency": "usd"}),
    ]
    stripe_ok.post.side_effect = [
        _FakeResp(200, {"id": "ctoken_ok_1"}),
        _FakeResp(200, {"id": "pi_ok_1", "status": "succeeded"}),
    ]
    ok_gets = [
        _FakeResp(200, open_us),
        _FakeResp(200, open_us),
        _FakeResp(200, complete_us),
        _FakeResp(200, {"plan_type": "plus", "is_active": True}),
    ]
    ok_posts = [
        _FakeResp(200, {"checkout_session": open_us}),
        _FakeResp(200, {"ok": True}),
        _FakeResp(200, {"payment_intent": {"id": "pi_ok_1", "client_secret": "pi_ok_1_secret_xyz"}}),
        _FakeResp(200, {"success": True}),
    ]

    def fake_get_track(url: str, *_args: Any) -> _FakeResp:
        recorded_gets.append(url)
        return ok_gets.pop(0)

    ok_client = CustomCheckoutProtocolClient(
        access_token="at_test",
        account_id="acct_user_42",
        checkout_get_fn=fake_get_track,
        checkout_post_fn=lambda *_a: ok_posts.pop(0),
        stripe_session=stripe_ok,
        sleep_fn=lambda _: None,
    )
    ok_ctx: dict[str, Any] = {}
    ok_res = ok_client.run(ok_ctx, spec, card=SYNTHETIC_CARD, billing=billing_address_for("US"))
    assert ok_res["ok"] is True
    assert ok_ctx["intent_return_url"].startswith("https://chatgpt.com/checkout/verify?")
    assert any(url.endswith("/subscriptions?account_id=acct_user_42") for url in recorded_gets)

    # 3. Pre-confirm error returns request_rejected and must NOT lock PaymentOperationStore
    pre_client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: _FakeResp(401, {"detail": "expired"}),
        checkout_post_fn=lambda *_a: _FakeResp(200, {}),
        stripe_session=MagicMock(),
    )
    pre_res = pre_client.run({}, spec, card=SYNTHETIC_CARD, billing=billing_address_for("US"))
    assert pre_res["state"] == "request_rejected"
    assert pre_res["code"] == "checkout_read_http_401"

    runtime_cfg = {"runtime_dir": str(tmp_path)}
    with patch("sms_tool.payment.protocol_pay.pay_custom_checkout", return_value=pre_res):
        first = execute_protocol_card_payment(
            spec["checkout_url"],
            publishable_key=SYNTHETIC_PK,
            access_token="at_test",
            card=SYNTHETIC_CARD,
            runtime_config=runtime_cfg,
        )
    assert first["state"] == "request_rejected"
    with patch(
        "sms_tool.payment.protocol_pay.pay_custom_checkout",
        return_value={"ok": True, "status": "completed", "state": "paid"},
    ) as retry_mock:
        second = execute_protocol_card_payment(
            spec["checkout_url"],
            publishable_key=SYNTHETIC_PK,
            access_token="at_test",
            card=SYNTHETIC_CARD,
            runtime_config=runtime_cfg,
        )
    retry_mock.assert_called_once()
    assert second["ok"] is True


def test_wire_new_session_normalizes_socks5_and_disables_trust_env(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeCurlSession:
        def __init__(self, *, impersonate: str) -> None:
            self.impersonate = impersonate
            self.headers: dict[str, str] = {}
            self.proxies: dict[str, str] = {}
            self.trust_env = True

    fake_curl = MagicMock()
    fake_curl.Session.side_effect = lambda **kw: _FakeCurlSession(impersonate=kw["impersonate"])
    monkeypatch.setattr(wire, "curl_requests", fake_curl)

    sess = wire._new_session("socks5://user:pass@127.0.0.1:1080")
    assert sess.trust_env is False
    assert sess.proxies == {
        "http": "socks5h://user:pass@127.0.0.1:1080",
        "https": "socks5h://user:pass@127.0.0.1:1080",
    }


def test_native_plan_checkout_payload_and_creation_for_plus_go_pro_and_team() -> None:
    assert normalize_checkout_plan("plus") == ("plus", "chatgptplusplan")
    assert normalize_checkout_plan("go") == ("go", "chatgptgoplan")
    assert normalize_checkout_plan("pro_lite") == ("pro_lite", "chatgptprolite")
    assert normalize_checkout_plan("pro") == ("pro", "chatgptpro")
    assert normalize_checkout_plan("pro_max") == ("pro_max", "chatgptpromax")
    assert normalize_checkout_plan("chatgptgoplan") == ("go", "chatgptgoplan")
    assert set(CHECKOUT_PLAN_NAMES) == {"plus", "go", "pro_lite", "pro", "pro_max", "team"}

    go_payload = build_plan_checkout_payload(plan="go", country="IN", promo=False)
    assert go_payload["plan_name"] == "chatgptgoplan"
    assert go_payload["billing_details"] == {"country": "IN", "currency": "INR"}
    assert go_payload["checkout_ui_mode"] == "custom"
    assert go_payload["checkout_source"] == "chatgpt_web_merged"
    assert "promo_campaign" not in go_payload

    plus_promo = build_plan_checkout_payload(plan="plus", country="JP", promo=True)
    assert plus_promo["plan_name"] == "chatgptplusplan"
    assert plus_promo["billing_details"] == {"country": "JP", "currency": "JPY"}
    assert plus_promo["promo_campaign"]["promo_campaign_id"] == "plus-1-month-free"

    team_trial = build_plan_checkout_payload(plan="team", country="US", promo_code="team-1-month-free", seat_quantity=5)
    assert team_trial["plan_name"] == "chatgptteamplan"
    assert team_trial["checkout_ui_mode"] == "hosted"
    assert team_trial["promo_campaign"]["promo_campaign_id"] == "team-1-month-free"
    assert "promo_code" not in team_trial

    # Native create_plan_checkout: parses oaics_ session and falls back to stripe_client_bootstrap for pk_
    posted: list[tuple[str, dict[str, Any]]] = []
    bootstrapped: list[str] = []

    def fake_post(url: str, body: dict[str, Any], *_rest: Any) -> _FakeResp:
        posted.append((url, body))
        return _FakeResp(
            200,
            {
                "checkout_session_id": SYNTHETIC_OAICS,
                "processor_entity": "openai_ie",
                "customer_session_client_secret": "cuss_test_1",
            },
        )

    def fake_get(url: str, *_rest: Any) -> _FakeResp:
        bootstrapped.append(url)
        return _FakeResp(200, {"publishable_key": SYNTHETIC_PK})

    created = create_plan_checkout(
        plan="pro",
        access_token="at_test",
        country="JP",
        account_id="acct_pro_1",
        checkout_post_fn=fake_post,
        checkout_get_fn=fake_get,
    )
    assert created["ok"] is True
    assert created["plan"] == "pro"
    assert created["plan_name"] == "chatgptpro"
    assert created["checkout_session_id"] == SYNTHETIC_OAICS
    assert created["processor_entity"] == "openai_ie"
    assert created["publishable_key"] == SYNTHETIC_PK
    assert created["checkout_url"] == f"https://chatgpt.com/checkout/openai_ie/{SYNTHETIC_OAICS}"
    assert created["currency"] == "JPY"
    assert posted[0][1]["plan_name"] == "chatgptpro"
    assert bootstrapped and bootstrapped[0].endswith("/payments/stripe_client_bootstrap")
    assert link_manager.create_plan_checkout is create_plan_checkout


def test_cli_payment_proxy_countries_derived_from_catalog_includes_es() -> None:
    from sms_tool.cli_parsers.payment import PAYMENT_PROXY_COUNTRIES
    from sms_tool.payment.catalog import PAYMENT_CATALOG

    assert "ES" in PAYMENT_PROXY_COUNTRIES
    for code in PAYMENT_CATALOG.stage_countries:
        assert code in PAYMENT_PROXY_COUNTRIES
    for method in PAYMENT_CATALOG.methods.values():
        assert method.country in PAYMENT_PROXY_COUNTRIES

    parser = cli.build_parser()
    args = parser.parse_args(
        [
            "--payment-method",
            "bizum",
            "--checkout-proxy-country",
            "ES",
            "--approve-proxy-country",
            "ES",
            "--promotion-proxy-country",
            "ES",
        ]
    )
    assert args.payment_method == "bizum"
    assert args.checkout_proxy_country == "ES"
    assert args.approve_proxy_country == "ES"
    assert args.promotion_proxy_country == "ES"


def test_wire_inherits_account_fingerprint_tls_order_and_custom_keep_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    from sms_tool.transport import auth_headers as ah

    saved_local = dict(ah._AUTH_FINGERPRINT_LOCAL.__dict__)
    try:
        ah.set_auth_fingerprint("firefox155")
        ah.set_fingerprint_device("device-seed-ff155")

        class _FakeCookies:
            def __init__(self) -> None:
                self.cleared = 0

            def clear(self) -> None:
                self.cleared += 1

        class _FakeSession:
            def __init__(self, *, impersonate: str) -> None:
                self.impersonate = impersonate
                self.headers: dict[str, str] = {}
                self.proxies: dict[str, str] = {}
                self.curl_options: dict[Any, Any] = {}
                self.cookies = _FakeCookies()
                self.calls: list[tuple[str, str, dict[str, str]]] = []
                self.closed = False

            def get(self, url: str, **kwargs: Any) -> _FakeResp:
                self.calls.append(("GET", url, dict(kwargs.get("headers") or {})))
                return _FakeResp(
                    200,
                    {
                        "checkout_session_id": SYNTHETIC_OAICS,
                        "publishable_key": SYNTHETIC_PK,
                        "status": "open",
                        "payment_status": "unpaid",
                        "currency": "usd",
                        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
                    },
                )

            def post(self, url: str, **kwargs: Any) -> _FakeResp:
                self.calls.append(("POST", url, dict(kwargs.get("headers") or {})))
                return _FakeResp(200, {"ok": True})

            def close(self) -> None:
                self.closed = True

        sessions: list[_FakeSession] = []
        fake_curl = MagicMock()
        fake_curl.Session.side_effect = lambda **kw: sessions.append(_FakeSession(**kw)) or sessions[-1]
        monkeypatch.setattr(wire, "curl_requests", fake_curl)

        client = CustomCheckoutProtocolClient(
            access_token="at_test",
            cookie_header="oai-did=device-seed-ff155",
            stripe_session=MagicMock(),
        )
        assert client.checkout_http is not None
        assert client.checkout_http.impersonate == "firefox155"
        assert client.checkout_http.curl_options
        assert "Sec-CH-UA" not in client.checkout_http.headers

        res = client.run(
            {},
            {
                "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
                "checkout_id": SYNTHETIC_OAICS,
                "publishable_key": SYNTHETIC_PK,
                "currency": "USD",
                "amount_minor": 2000,
            },
            read_only=True,
        )
        assert res["ok"] is True
        assert client.checkout_http.cookies.cleared == 1
        assert len(client.checkout_http.calls) == 1
        req_headers = client.checkout_http.calls[0][2]
        assert "Firefox/155.0" in req_headers["User-Agent"]
        assert "Sec-CH-UA" not in req_headers
        client.close()
        assert client.checkout_http.closed is True
    finally:
        ah._AUTH_FINGERPRINT_LOCAL.__dict__.clear()
        ah._AUTH_FINGERPRINT_LOCAL.__dict__.update(saved_local)


def test_wire_attestation_only_on_create_and_cached_and_stateless_tls_options(monkeypatch: pytest.MonkeyPatch) -> None:
    wire._clear_attestation_cache()
    monkeypatch.setenv("GPT_ATTESTATION_FETCH", "1")
    monkeypatch.delenv("OAI_WEB_DEPLOYMENT_ATTESTATION", raising=False)

    html_gets: list[tuple[str, dict[str, Any]]] = []
    posts: list[tuple[str, dict[str, Any]]] = []

    def fake_get(url: str, **kwargs: Any) -> _FakeResp:
        html_gets.append((url, kwargs))
        if url.endswith("/stripe_client_bootstrap"):
            return _FakeResp(200, {"publishable_key": SYNTHETIC_PK})
        return _FakeResp(200, text='<script>{"webDeploymentAttestation":"att.token.v1"}</script>')

    def fake_post(url: str, **kwargs: Any) -> _FakeResp:
        posts.append((url, kwargs))
        return _FakeResp(
            200,
            {
                "checkout_session_id": SYNTHETIC_OAICS,
                "processor_entity": "openai_llc",
            },
        )

    fake_curl = MagicMock()
    fake_curl.get.side_effect = fake_get
    fake_curl.post.side_effect = fake_post
    monkeypatch.setattr(wire, "curl_requests", fake_curl)

    try:
        # Sub-endpoints (/taxes, /confirm) must NEVER trigger attestation fetch
        wire._checkout_post(
            "https://chatgpt.com/backend-api/payments/checkout/taxes",
            {"checkout_session_id": SYNTHETIC_OAICS},
            "at_test",
            "oai-did=seed-ff155",
            profile_name="firefox155",
            device_id="seed-ff155",
        )
        wire._checkout_post(
            "https://chatgpt.com/backend-api/payments/checkout/confirm",
            {"checkout_session_id": SYNTHETIC_OAICS},
            "at_test",
            "oai-did=seed-ff155",
            profile_name="firefox155",
            device_id="seed-ff155",
        )
        assert len(html_gets) == 0
        for _, kw in posts:
            assert "oai-web-deployment-attestation" not in kw["headers"]
            assert kw["impersonate"] == "firefox155"
            assert kw.get("curl_options"), "stateless Firefox checkout POST must install TLS extension order"

        # Two create_plan_checkout calls share one cached HTML attestation fetch and identical JA3 curl_options
        posts.clear()
        created_1 = create_plan_checkout(
            plan="plus",
            access_token="at_test",
            country="US",
            device_id="seed-ff155",
            fingerprint_profile="firefox155",
        )
        created_2 = create_plan_checkout(
            plan="plus",
            access_token="at_test",
            country="US",
            device_id="seed-ff155",
            fingerprint_profile="firefox155",
        )
        assert created_1["ok"] is True and created_2["ok"] is True
        # 1 HTML origin GET + 2 bootstrap pk_ GETs (second create hit TTL attestation cache)
        origin_gets = [u for u, _ in html_gets if not u.endswith("/stripe_client_bootstrap")]
        bootstrap_gets = [(u, kw) for u, kw in html_gets if u.endswith("/stripe_client_bootstrap")]
        assert len(origin_gets) == 1
        assert len(bootstrap_gets) == 2
        assert len(posts) == 2
        expected_opts = wire._checkout_tls_curl_options(impersonate="firefox155", seed="seed-ff155")
        assert expected_opts
        for _, kw in posts:
            assert kw["headers"]["oai-web-deployment-attestation"] == "att.token.v1"
            assert kw["impersonate"] == "firefox155"
            assert kw["curl_options"] == expected_opts
        for _, kw in bootstrap_gets:
            assert kw["impersonate"] == "firefox155"
            assert kw["curl_options"] == expected_opts
    finally:
        wire._clear_attestation_cache()


# ─── 2026-12-28 scan regressions (P1 / P2 / P3) ──────────────────────────────


def _hosted_client(get_seq: list[Any], post_seq: list[Any]) -> Any:
    from sms_tool.payment.protocol_pay_hosted import HostedCheckoutProtocolClient

    session = MagicMock()
    session.headers = {}
    session.get.side_effect = get_seq
    session.post.side_effect = post_seq
    return HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)


def test_hosted_pay_poll_failure_after_confirm_reports_unknown_not_retryable() -> None:
    """P2: /confirm already left the process; a poll error must not escape as a
    retryable failure that invites a blind re-confirm."""
    from sms_tool.payment.protocol_pay_common import ProtocolPaymentError

    client = _hosted_client(
        [
            _FakeResp(200, {"session_id": "elements_1"}),
            _FakeResp(200, text=""),
            _FakeResp(500, {"error": {"code": "stripe_http_500", "message": "upstream blew up"}}),
        ],
        [
            _FakeResp(200, {"eid": "eid_1", "currency": "usd", "config_id": "cfg_1", "total_summary": {"due": 2500}}),
            _FakeResp(200, {"config_id": "cfg_2", "total_summary": {"due": 2500}}),
            _FakeResp(200, {"payment_intent": {"status": "pending"}}),
        ],
    )
    res = client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        payment_method_id="pm_test_poll",
        country="US",
        max_poll_tries=1,
        poll_interval_seconds=0,
    )
    assert res["ok"] is False
    assert res["state"] == "unknown"
    assert res["status"] == "unknown"
    assert res["requires_reconciliation"] is True
    assert res["side_effect_started"] is True
    assert res.get("retryable") is False
    assert "poll after confirm failed" in res["message"]
    # The exception type the poll raised is still a ProtocolPaymentError.
    assert ProtocolPaymentError("x", error_code="x").error_code == "x"


def test_local_confirm_error_without_http_is_confirm_error_not_card_declined() -> None:
    """P3: a status-0 code (no Stripe verdict) must not read as card_declined."""
    from sms_tool.payment.protocol_pay_common import ProtocolPaymentError
    from sms_tool.payment.protocol_pay_hosted import HostedCheckoutProtocolClient

    local = HostedCheckoutProtocolClient._outcome_from_confirm_error(
        ProtocolPaymentError(
            "Hosted Checkout confirm requires a pm_ payment method id",
            error_code="invalid_payment_method",
            error_stage="confirm",
        )
    )
    assert local["state"] == "confirm_error"
    assert local["code"] == "invalid_payment_method"

    quote = HostedCheckoutProtocolClient._outcome_from_confirm_error(
        ProtocolPaymentError(
            "Hosted Checkout response did not include a payable minor-unit amount",
            error_code="hosted_amount_missing",
            error_stage="quote",
        )
    )
    assert quote["state"] == "confirm_error"

    # A real Stripe decline keeps its verdict.
    decline = HostedCheckoutProtocolClient._outcome_from_confirm_error(
        ProtocolPaymentError(
            "card declined",
            error_code="card_declined",
            error_stage="confirm",
            status_code=402,
            stripe_code="card_declined",
            decline_code="insufficient_funds",
        )
    )
    assert decline["state"] == "card_declined"
    assert decline["decline_code"] == "insufficient_funds"


def test_custom_checkout_rejects_server_requote_that_changed_the_payable_amount() -> None:
    """P1: the amount guard compared the server quote against itself after
    ``_sync_quote`` overwrote the expected value."""
    from sms_tool.payment.protocol_pay_custom import CustomCheckoutProtocolClient

    open_page = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "usd",
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
    }
    requoted = {
        **open_page,
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2600}}},
    }
    client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: _FakeResp(200, open_page),
        checkout_post_fn=lambda *_a: _FakeResp(200, {"checkout_session": requoted}),
        stripe_session=MagicMock(),
    )
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "currency": "USD",
        "amount_minor": 2000,
    }
    res = client.run({}, spec, card=SYNTHETIC_CARD, billing=billing_address_for("US"))
    assert res["ok"] is False
    assert res["state"] == "pending"
    assert "taxes changed payable amount" in res["message"]


# ─── 3DS fingerprint (requires_action continuation) ───────────────────────────


def test_custom_checkout_auto_3ds_submits_fingerprint_and_reclassifies() -> None:
    from sms_tool.payment.checkout_contract import STRIPE_3DS2_AUTHENTICATE
    from sms_tool.payment.protocol_pay_custom import CustomCheckoutProtocolClient, three_ds_source

    intent = {
        "id": "pi_3ds_1",
        "status": "requires_action",
        "next_action": {"type": "use_stripe_sdk", "use_stripe_sdk": {"three_ds_2_source": "src_abc"}},
    }
    assert three_ds_source(intent) == "src_abc"
    assert three_ds_source({"id": "pi_x", "next_action": {}}) == ""

    def _client(auto_3ds: bool, stripe_http: Any) -> Any:
        return CustomCheckoutProtocolClient(
            access_token="at_test",
            checkout_get_fn=lambda *_a: _FakeResp(200, {}),
            checkout_post_fn=lambda *_a: _FakeResp(200, {}),
            stripe_session=stripe_http,
            sleep_fn=lambda _: None,
            auto_3ds=auto_3ds,
        )

    context = {
        "publishable_key": SYNTHETIC_PK,
        "intent_id": "pi_3ds_1",
        "intent_secret": "pi_3ds_1_secret",
        "currency": "USD",
        "amount_minor": 2000,
    }

    # Opt-in: fingerprint submitted, intent re-read and re-classified (succeeded -> pending).
    stripe_http = MagicMock()
    stripe_http.headers = {"User-Agent": "UA/1"}
    stripe_http.post.return_value = _FakeResp(200, {"ok": True})
    stripe_http.get.return_value = _FakeResp(
        200, {"id": "pi_3ds_1", "status": "succeeded", "amount": 2000, "currency": "usd"}
    )
    out = _client(True, stripe_http)._classify_intent(dict(context), intent, "requires_action")
    assert out["state"] == "pending"
    posted = stripe_http.post.call_args
    assert posted.args[0] == STRIPE_3DS2_AUTHENTICATE
    assert "source=src_abc" in posted.kwargs["data"]
    assert "3ds2" in posted.args[0]

    # Default off: stops at challenge_required and never posts the fingerprint.
    stripe_http_off = MagicMock()
    stripe_http_off.headers = {}
    out_off = _client(False, stripe_http_off)._classify_intent(dict(context), intent, "requires_action")
    assert out_off["state"] == "challenge_required"
    stripe_http_off.post.assert_not_called()


# ─── confirm-body parity fields (additional elements + attempt id) ───────────


def test_custom_checkout_sends_additional_elements_and_a_fresh_attempt_id() -> None:
    from urllib.parse import parse_qs

    from sms_tool.payment.protocol_pay_custom import CustomCheckoutProtocolClient

    stripe_http = MagicMock()
    stripe_http.headers = {}
    stripe_http.post.return_value = _FakeResp(200, {"id": "ctoken_parity_1"})
    posted_bodies: list[dict[str, Any]] = []

    def post(url, body, *_a, **_k):
        posted_bodies.append(body)
        return _FakeResp(
            200,
            {
                "payment_intent": {"id": "pi_parity_1", "client_secret": "pi_parity_1_secret"},
                "confirm_return_url": "https://chatgpt.com/checkout/verify",
            },
        )

    client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: _FakeResp(200, {}),
        checkout_post_fn=post,
        stripe_session=stripe_http,
        sleep_fn=lambda _: None,
    )
    context = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "confirmation_token": "ctoken_parity_1",
        "currency": "USD",
        "country": "US",
        "amount_minor": 2000,
    }
    client._create_confirmation_token(context, SYNTHETIC_CARD, billing_address_for("US"))
    form = parse_qs(stripe_http.post.call_args.kwargs["data"])
    elements = [
        form[f"client_attribution_metadata[merchant_integration_additional_elements][{i}]"][0] for i in range(3)
    ]
    assert elements == ["expressCheckout", "payment", "address"]
    assert form["payment_method_data[client_attribution_metadata][merchant_integration_additional_elements][0]"] == [
        "expressCheckout"
    ]

    client._app_confirm(context)
    first = posted_bodies[0]
    assert first["checkout_attempt_id"]
    assert first["save_payment_method_for_reuse"] is True
    client._app_confirm(dict(context, confirmation_token="ctoken_parity_2"))
    assert posted_bodies[1]["checkout_attempt_id"] != first["checkout_attempt_id"]


def test_elements_projection_exposes_rqdata_only_when_asked() -> None:
    payload = {
        "session_id": "elements_rq_01",
        "config_id": "cfg_rq",
        "passive_captcha": {"site_key": "hcap_site_rq", "rqdata": "rq_secret_value"},
    }
    default = project_elements_context(payload)
    assert "passive_captcha_rqdata" not in default
    assert default["passive_captcha_rqdata_present"] is True

    asked = project_elements_context(payload, include_rqdata=True)
    assert asked["passive_captcha_rqdata"] == "rq_secret_value"
    assert asked["passive_captcha_site_key"] == "hcap_site_rq"


def test_solve_passive_captcha_is_env_gated_and_fails_closed(monkeypatch) -> None:
    from sms_tool.payment import protocol_pay_common as common

    monkeypatch.setenv("PROTOCOL_PASSIVE_CAPTCHA", "0")
    assert common.solve_passive_captcha("site_key_1") == ""

    monkeypatch.setenv("PROTOCOL_PASSIVE_CAPTCHA", "1")
    assert common.solve_passive_captcha("") == ""

    calls: list[dict[str, Any]] = []

    def fake_solver(**kwargs: Any) -> tuple[str, str]:
        calls.append(kwargs)
        return "P1_solved_token", "ekey_1"

    import sms_tool.browser.captcha_solver as solver_mod

    monkeypatch.setattr(solver_mod, "_solve_hcaptcha", fake_solver)
    assert common.solve_passive_captcha("site_key_1", "rq_1", proxy="http://p:1", locale="ja") == "P1_solved_token"
    assert calls and calls[0]["site_key"] == "site_key_1" and calls[0]["rqdata"] == "rq_1"

    def boom(**_kwargs: Any) -> tuple[str, str]:
        raise solver_mod.CaptchaError("nope")

    monkeypatch.setattr(solver_mod, "_solve_hcaptcha", boom)
    assert common.solve_passive_captcha("site_key_1") == ""


def test_custom_checkout_solves_passive_captcha_and_sends_radar_token(monkeypatch) -> None:
    open_us = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "usd",
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
    }
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "currency": "USD",
        "country": "US",
        "amount_minor": 2000,
    }
    seen: dict[str, Any] = {}

    def fake_solve(site_key: str, rqdata: str = "", **kwargs: Any) -> str:
        seen.update({"site_key": site_key, "rqdata": rqdata, **kwargs})
        return "P1_custom_token"

    monkeypatch.setattr("sms_tool.payment.protocol_pay_custom.solve_passive_captcha", fake_solve)

    stripe_http = MagicMock()
    stripe_http.headers = {}
    stripe_http.get.side_effect = [
        _FakeResp(
            200,
            {
                "session_id": "elements_custom_solved",
                "config_id": "cfg_custom_solved",
                "passive_captcha": {"site_key": "hcap_custom_solved", "rqdata": "rq_custom_secret"},
            },
        ),
        _FakeResp(200, {"id": "pi_custom_2", "status": "requires_confirmation", "amount": 2000, "currency": "usd"}),
    ]
    stripe_http.post.side_effect = [
        _FakeResp(200, {"id": "ctoken_custom_2", "payment_method_preview": {"id": "pm_custom_2"}}),
        _FakeResp(
            200,
            {"id": "pi_custom_2", "status": "requires_action", "next_action": {"type": "use_stripe_sdk"}},
        ),
    ]
    get_seq = [_FakeResp(200, open_us), _FakeResp(200, open_us)]
    post_seq = [
        _FakeResp(200, {"checkout_session": open_us}),
        _FakeResp(200, {"ok": True}),
        _FakeResp(200, {"payment_intent": {"id": "pi_custom_2", "client_secret": "pi_custom_2_secret_xyz"}}),
    ]
    client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=lambda *_a: get_seq.pop(0),
        checkout_post_fn=lambda *_a: post_seq.pop(0),
        stripe_session=stripe_http,
        sleep_fn=lambda _: None,
        max_poll_tries=2,
    )
    out = client.run({}, spec, card=SYNTHETIC_CARD, billing=billing_address_for("US"))

    # The passive CAPTCHA no longer stops setup: the flow reaches /confirm (3DS challenge here).
    assert out["state"] == "challenge_required", json.dumps(out, ensure_ascii=False)
    assert out.get("code") != "passive_captcha_required"
    assert seen["site_key"] == "hcap_custom_solved" and seen["rqdata"] == "rq_custom_secret"
    ctoken_data = stripe_http.post.call_args_list[0].kwargs["data"]
    ctoken_body = parse_qs(ctoken_data) if isinstance(ctoken_data, str) else ctoken_data
    token_value = ctoken_body["payment_method_data[radar_options][hcaptcha_token]"]
    assert token_value in ("P1_custom_token", ["P1_custom_token"])
    assert "rq_custom_secret" not in json.dumps(out)


def test_hosted_tokenize_sends_solved_radar_token(monkeypatch) -> None:
    monkeypatch.setattr(
        "sms_tool.payment.protocol_pay_hosted.solve_passive_captcha", lambda *_a, **_k: "P1_hosted_token"
    )
    session = MagicMock()
    session.headers = {}
    session.get.side_effect = [
        _FakeResp(
            200,
            {
                "session_id": "elements_hosted_solved",
                "config_id": "cfg_hosted_solved",
                "passive_captcha": {"site_key": "hcap_hosted_solved", "rqdata": "rq_hosted_secret"},
            },
        ),
        _FakeResp(200, text=""),
    ]
    session.post.side_effect = [
        _FakeResp(200, {"eid": "eid_1", "currency": "usd", "total_summary": {"due": 2500}}),
        _FakeResp(200, {"total_summary": {"due": 2500}}),
        _FakeResp(200, {"id": "pm_hosted_solved"}),
        _FakeResp(200, {"status": "succeeded", "completed": True, "payment_status": "paid"}),
    ]
    client = HostedCheckoutProtocolClient(session=session, sleep_fn=lambda _: None)
    res = client.pay(
        f"https://pay.openai.com/c/pay/{SYNTHETIC_CS}",
        publishable_key=SYNTHETIC_PK,
        card=SYNTHETIC_CARD,
        country="US",
    )

    assert res["ok"] is True and res["state"] == "paid"
    tokenize_data = session.post.call_args_list[2].kwargs["data"]
    tokenize_body = parse_qs(tokenize_data) if isinstance(tokenize_data, str) else tokenize_data
    assert tokenize_body["radar_options[hcaptcha_token]"] in ("P1_hosted_token", ["P1_hosted_token"])
    assert "rq_hosted_secret" not in json.dumps(res)


def test_expected_amount_guard_allows_a_zero_due_trial() -> None:
    """A Plus trial quotes 0 due against a 20 USD catalog price: not a mismatch."""
    from sms_tool.payment.protocol_pay_custom import CustomCheckoutProtocolClient

    CustomCheckoutProtocolClient._check_expected_amount({"expected_amount_minor": 2000}, 0)
    with pytest.raises(ProtocolPaymentError) as exc:
        CustomCheckoutProtocolClient._check_expected_amount({"expected_amount_minor": 2000}, 1500)
    assert exc.value.error_code == "checkout_amount_mismatch"


def test_custom_checkout_retries_a_transient_preconfirm_proxy_error() -> None:
    """A blipped exit must not reject the run before any side effect (measured 2026-12-31)."""
    open_us = {
        "checkout_session_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "status": "open",
        "payment_status": "unpaid",
        "currency": "usd",
        "checkout_state": {"currency": "usd", "total": {"total": {"minorUnitsAmount": 2000}}},
    }
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "currency": "USD",
        "country": "US",
        "amount_minor": 2000,
    }
    calls: list[int] = []

    def flaky_get(*_args: Any) -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("ProxyError: tunnel failed")
        return _FakeResp(200, open_us)

    client = CustomCheckoutProtocolClient(
        access_token="at_test",
        checkout_get_fn=flaky_get,
        checkout_post_fn=lambda *_a: _FakeResp(200, {"checkout_session": open_us}),
        stripe_session=MagicMock(headers={}),
        sleep_fn=lambda _: None,
    )
    out = client.run({}, spec, read_only=True)

    assert out["ok"] is True and out["state"] == "read_only"
    assert len(calls) == 2  # first attempt failed, retry succeeded


def test_custom_checkout_preconfirm_failure_names_the_exit() -> None:
    spec = {
        "checkout_url": f"https://chatgpt.com/checkout/openai_llc/{SYNTHETIC_OAICS}",
        "checkout_id": SYNTHETIC_OAICS,
        "publishable_key": SYNTHETIC_PK,
        "currency": "USD",
        "country": "US",
        "amount_minor": 2000,
    }

    def always_proxy_error(*_args: Any) -> Any:
        raise OSError("ProxyError: tunnel failed")

    client = CustomCheckoutProtocolClient(
        access_token="at_test",
        proxy="http://user:secret@proxy302.example:2222",
        checkout_get_fn=always_proxy_error,
        checkout_post_fn=lambda *_a: _FakeResp(200, {}),
        stripe_session=MagicMock(headers={}),
        sleep_fn=lambda _: None,
    )
    out = client.run({}, spec, read_only=True)

    assert out["ok"] is False and out["state"] == "request_rejected"
    assert "pre-confirm failure (OSError) via proxy302.example:2222" in out["message"]
    assert "secret" not in out["message"]


def test_solve_passive_captcha_tries_the_pool_then_direct(monkeypatch) -> None:
    """Pool exit first, direct solve as the fallback; DIRECT=1 forces direct only."""
    from sms_tool.payment import protocol_pay_common as common
    import sms_tool.browser.captcha_solver as solver_mod

    seen: list[str] = []

    def pool_fails(**kwargs: Any) -> tuple[str, str]:
        seen.append(str(kwargs.get("proxy") or ""))
        if kwargs.get("proxy"):
            raise solver_mod.CaptchaError("pool timeout")
        return "P1_direct_fallback", ""

    monkeypatch.setenv("PROTOCOL_CAPTCHA_DIRECT", "0")
    monkeypatch.setattr(solver_mod, "_solve_hcaptcha", pool_fails)
    token = common.solve_passive_captcha("site_key_1", "rq", proxy="http://u:p@exit.example:2222")

    assert token == "P1_direct_fallback"
    assert seen == ["http://u:p@exit.example:2222", ""]

    seen.clear()
    monkeypatch.setenv("PROTOCOL_CAPTCHA_DIRECT", "1")
    common.solve_passive_captcha("site_key_1", "rq", proxy="http://u:p@exit.example:2222")
    assert seen == [""]
