"""Dual-mode Python vs Rust parity tests for Wave-23 `rust-anything` PyO3 units.

Covers all 6 Wave-23 additions across `sms-accounts-rs`, `sms-kernel-rs`, and `sms-payment-rs`:
1. `recovery-state-classify-rs` (`sms_accounts_rs.recovery_state_classify`):
   `is_permanently_deactivated`, `_is_pre_otp_proxy_retryable`, `_relogin_spent_email_code`, `_relogin_failure_shape`
2. `account-promotion-parse-rs` (`sms_accounts_rs.account_promotion_parse`):
   `_extract_personal_account_id`, `parse_accounts_check`, `parse_coupon_check`
3. `geo-payload-parse-rs` (`sms_kernel_rs.geo_payload_parse`):
   `_extract_asn`, `_parse_trace_fields` / `_parse_trace`, `_normalize_geo_fields` / `normalize_geo_response` / `_parse_json`
4. `protocol-payment-rs` (`sms_payment_rs.protocol_payment`):
   `normalize_card`, `payment_intent_from_confirm`, `project_elements_context`
5. `extract-server-parse-rs` (`sms_payment_rs.extract_server_parse`):
   `_scrub_secret_text`, `_parse_server_body`
6. `auth-headers-rs` (`sms_kernel_rs.auth_headers`):
   `_extract_chatgpt_client_version` / `observe_chatgpt_document`, `validate_protocol_fingerprint`
"""

from __future__ import annotations

import json
import logging

import pytest

from sms_tool.accounts import account_promotion, recovery_state
from sms_tool.geo import resolver
from sms_tool.pay_link import extract_server
from sms_tool.payment import protocol_codec
from sms_tool.transport import auth_headers, fingerprint_profiles


def _require_native(obj: object, label: str) -> None:
    if obj is None:
        pytest.skip(f"{label} native extension not built")


def test_wave23_recovery_state_classify_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native(recovery_state._NATIVE_IS_PERMANENTLY_DEACTIVATED, "sms_accounts_rs.recovery_state_classify")
    _require_native(recovery_state._NATIVE_IS_PRE_OTP_PROXY_RETRYABLE, "sms_accounts_rs.recovery_state_classify")
    _require_native(recovery_state._NATIVE_RELOGIN_SPENT_EMAIL_CODE, "sms_accounts_rs.recovery_state_classify")
    _require_native(recovery_state._NATIVE_RELOGIN_FAILURE_SHAPE, "sms_accounts_rs.recovery_state_classify")

    accounts = [
        None,
        "not-a-dict",
        {},
        {"status": "registered", "email": "ok@example.test", "huge_blob": "x" * 16_384},
        {"status": "ACCOUNT_DEACTIVATED"},
        {"status": "registered", "error": "This account has been deactivated."},
        {"status": "at_invalid", "terminal_failure": {"code": "account_deatived", "reason": "upstream"}},
        {"status": "registered", "raw_json": '{"account_scan_status":"Your account has been deleted"}'},
        {"status": "registered", "raw_json": "{malformed-json"},
    ]
    relogins = [
        None,
        {},
        {"ok": True, "error": "session_circuit_open"},
        {"ok": False, "terminal": True, "error": "session_circuit_open"},
        {"ok": False, "error": "mailbox_auth_invalid"},
        {"ok": False, "error": "account_deactivated"},
        {"ok": False, "error": "session_circuit_open:http_429"},
        {"ok": False, "error": "existing_login_continue_failed:503"},
        {"ok": False, "error": "curl: (35) TLS connect error: OPENSSL_internal"},
        {"error": "existing_login_password_required"},
        {"error": "existing_login_password_verify_failed_before_otp"},
        {"error": "email_otp_timeout"},
        {"error": "mailbox_read_failed"},
        {
            "attempts": [
                {
                    "mode": "chatgpt_email_otp",
                    "error": '请求超时_otp_step {"status": 429, "code": "rate_limit_exceeded"}',
                    "last_status": "429",
                },
                {
                    "mode": "web_session",
                    "error": "session_expired_" + ("长" * 90) + '{"status": 401}',
                },
            ]
        },
    ]

    rust_deact = [recovery_state.is_permanently_deactivated(a) for a in accounts]  # type: ignore[arg-type]
    rust_pre_otp = [recovery_state._is_pre_otp_proxy_retryable(r) for r in relogins]
    rust_spent = [recovery_state._relogin_spent_email_code(r) for r in relogins]
    rust_shape = [recovery_state._relogin_failure_shape(r) for r in relogins]

    monkeypatch.setattr(recovery_state, "_NATIVE_IS_PERMANENTLY_DEACTIVATED", None)
    monkeypatch.setattr(recovery_state, "_NATIVE_IS_PRE_OTP_PROXY_RETRYABLE", None)
    monkeypatch.setattr(recovery_state, "_NATIVE_RELOGIN_SPENT_EMAIL_CODE", None)
    monkeypatch.setattr(recovery_state, "_NATIVE_RELOGIN_FAILURE_SHAPE", None)

    py_deact = [recovery_state.is_permanently_deactivated(a) for a in accounts]  # type: ignore[arg-type]
    py_pre_otp = [recovery_state._is_pre_otp_proxy_retryable(r) for r in relogins]
    py_spent = [recovery_state._relogin_spent_email_code(r) for r in relogins]
    py_shape = [recovery_state._relogin_failure_shape(r) for r in relogins]

    assert rust_deact == py_deact
    assert rust_pre_otp == py_pre_otp
    assert rust_spent == py_spent
    assert rust_shape == py_shape


def test_wave23_account_promotion_parse_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native(account_promotion._NATIVE_EXTRACT_PERSONAL_ACCOUNT_ID, "sms_accounts_rs.account_promotion_parse")
    _require_native(account_promotion._NATIVE_PARSE_ACCOUNTS_CHECK, "sms_accounts_rs.account_promotion_parse")
    _require_native(account_promotion._NATIVE_PARSE_COUPON_CHECK, "sms_accounts_rs.account_promotion_parse")
    native_parse_check = account_promotion._NATIVE_PARSE_ACCOUNTS_CHECK
    native_parse_coupon = account_promotion._NATIVE_PARSE_COUPON_CHECK
    assert native_parse_check is not None and native_parse_coupon is not None

    uuid_ws = "11111111-1111-4111-8111-111111111111"
    uuid_personal = "22222222-2222-4222-8222-222222222222"
    bodies = [
        None,
        {},
        {"accounts": {}},
        {
            "accounts": {
                uuid_ws: {"account": {"structure": "workspace", "plan_type": "team"}},
                uuid_personal: {
                    "account": {"id": uuid_personal, "structure": "personal", "plan_type": "free"},
                    "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
                    "eligible_promo_campaigns": {
                        "plus": {
                            "id": "plus-2-months-50-pct-off",
                            "metadata": {
                                "title": "50% off",
                                "discount": {"percentage": 50},
                                "duration": {"num_periods": 2, "period": "month"},
                            },
                        }
                    },
                    "eligible_offers": {"offers": [{"id": "offer-a"}, {"id": ""}, "skip"]},
                },
            }
        },
        {
            "data": {
                "accounts": {
                    "default": {
                        "account": {"account_id": "default", "plan_type": "free"},
                        "entitlement": {"has_active_subscription": False},
                        "eligible_promo_campaigns": {"plus": {}},
                    }
                }
            }
        },
    ]
    coupons = [
        None,
        {},
        {
            "coupon": "plus-1-month-free",
            "state": "ELIGIBLE",
            "redemption": {"redeemed": False, "expires_at": "2026-12-31T00:00:00Z"},
        },
        {
            "coupon": "team-1-month-free",
            "status": "ineligible",
            "ineligibility_reason": "prior_introductory_offer_redeemed",
            "redemption": {"redeemed": True, "workspace_redeemed_at": "2026-10-01T00:00:00Z"},
        },
    ]

    rust_checks = [
        account_promotion.parse_accounts_check(b, account_id=aid)
        for b in bodies
        for aid in ("", uuid_personal, "default")
    ]
    rust_raw_checks = [
        native_parse_check(json.dumps(b), uuid_personal, raw_json=True) for b in bodies if isinstance(b, dict)
    ]
    rust_coupons = [account_promotion.parse_coupon_check(c) for c in coupons]
    rust_raw_coupons = [native_parse_coupon(json.dumps(c), raw_json=True) for c in coupons if isinstance(c, dict)]
    with pytest.raises(ValueError):
        native_parse_check("{bad", "", raw_json=True)
    with pytest.raises(ValueError):
        native_parse_coupon("{bad", raw_json=True)
    with pytest.raises(TypeError):
        native_parse_coupon("[1, 2]", raw_json=True)

    monkeypatch.setattr(account_promotion, "_NATIVE_EXTRACT_PERSONAL_ACCOUNT_ID", None)
    monkeypatch.setattr(account_promotion, "_NATIVE_PARSE_ACCOUNTS_CHECK", None)
    monkeypatch.setattr(account_promotion, "_NATIVE_PARSE_COUPON_CHECK", None)

    py_checks = [
        account_promotion.parse_accounts_check(b, account_id=aid)
        for b in bodies
        for aid in ("", uuid_personal, "default")
    ]
    py_raw_checks = [
        account_promotion.parse_accounts_check(b, account_id=uuid_personal) for b in bodies if isinstance(b, dict)
    ]
    py_coupons = [account_promotion.parse_coupon_check(c) for c in coupons]
    py_raw_coupons = [account_promotion.parse_coupon_check(c) for c in coupons if isinstance(c, dict)]

    assert rust_checks == py_checks
    assert rust_raw_checks == py_raw_checks
    assert rust_coupons == py_coupons
    assert rust_raw_coupons == py_raw_coupons


def test_wave23_geo_payload_parse_matches_python_fallback_and_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _require_native(resolver._NATIVE_EXTRACT_ASN, "sms_kernel_rs.geo_payload_parse")
    _require_native(resolver._NATIVE_PARSE_TRACE_FIELDS, "sms_kernel_rs.geo_payload_parse")
    _require_native(resolver._NATIVE_NORMALIZE_GEO_FIELDS, "sms_kernel_rs.geo_payload_parse")

    traces = [
        "",
        "fl=21f\nip=203.0.113.77\nloc=jp\nts=123\n",
        "loc=DE",
        "ip=1.1.1.1\nno_loc_here=1\n",
    ]
    geo_docs = [
        None,
        {},
        {
            "ip": "203.0.113.5",
            "country": "Philippines",
            "country_code": "ph",
            "region": "Metro Manila",
            "city": "Manila",
            "timezone": {"id": "Asia/Manila"},
            "connection": {"asn": 9299, "isp": "PLDT", "org": "PLDT Inc"},
            "security": {"proxy": False, "vpn": True, "hosting": 1},
            "hostname": "Exit-Node.Example.NET",
        },
        {
            "query": "198.51.100.8",
            "country": "Philippines",
            "regionName": "NCR",
            "timezone": "Asia/Manila",
            "org": "  as15169 Google LLC",
            "privacy": {"hosting": True},
        },
    ]

    with caplog.at_level(logging.WARNING, logger="sms_tool.geo.resolver"):
        rust_traces = [resolver._parse_trace(t) for t in traces]
        rust_geos = [resolver.normalize_geo_response(d) for d in geo_docs]
        rust_json_geos = [resolver._parse_json(json.dumps(d)) for d in geo_docs if isinstance(d, dict)]
        rust_warnings = [rec.message for rec in caplog.records]

    caplog.clear()
    monkeypatch.setattr(resolver, "_NATIVE_EXTRACT_ASN", None)
    monkeypatch.setattr(resolver, "_NATIVE_PARSE_TRACE_FIELDS", None)
    monkeypatch.setattr(resolver, "_NATIVE_NORMALIZE_GEO_FIELDS", None)

    with caplog.at_level(logging.WARNING, logger="sms_tool.geo.resolver"):
        py_traces = [resolver._parse_trace(t) for t in traces]
        py_geos = [resolver.normalize_geo_response(d) for d in geo_docs]
        py_json_geos = [resolver._parse_json(json.dumps(d)) for d in geo_docs if isinstance(d, dict)]
        py_warnings = [rec.message for rec in caplog.records]

    assert rust_traces == py_traces
    assert rust_geos == py_geos
    assert rust_json_geos == py_json_geos
    assert rust_warnings == py_warnings


def test_wave23_protocol_payment_extensions_match_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native(protocol_codec._NATIVE_NORMALIZE_CARD, "sms_payment_rs.protocol_payment")
    _require_native(protocol_codec._NATIVE_PAYMENT_INTENT_FROM_CONFIRM, "sms_payment_rs.protocol_payment")
    _require_native(protocol_codec._NATIVE_PROJECT_ELEMENTS_CONTEXT, "sms_payment_rs.protocol_payment")

    cards = [
        None,
        {"number": "4242-4242 4242 4242", "cvc": " 042 ", "exp_month": "03", "exp_year": "29"},
        {"number": "4111", "cvc": "123", "exp_month": "12", "exp_year": "2029"},
        {"number": "4242424242424242", "cvc": "12", "exp_month": "12", "exp_year": "2029"},
        {"number": "4242424242424242", "cvc": "123", "exp_month": "13", "exp_year": "2029"},
        {"number": "4242424242424242", "cvc": "123", "exp_month": "12", "exp_year": "209"},
    ]
    confirms = [
        {},
        {"payment_intent": {"id": "pi_abc", "client_secret": "pi_abc_secret_1"}, "return_url": "https://chatgpt.com"},
        {
            "submission_attempt": {"setup_intent": {"client_secret": "seti_9_secret_z"}},
            "confirm_return_url": "https://x",
        },
        {"payment_intent": "cs_live_not_an_intent", "client_secret": "pi_from_sec_secret_2"},
    ]
    elements = [
        None,
        {},
        {
            "session_id": "elements_session_123",
            "config_id": "cfg_abc",
            "customer": {"customer_session": {"customer": {"id": "cus_nested99"}}},
            "merchant_country": "jp",
            "merchant_currency": "JPY",
            "livemode": True,
            "experiments_data": {"experiment_assignments": {"link_global_holdback": "control", "bad key!": "x"}},
            "ordered_payment_method_types_and_wallets": ["card", "paypal", "card"],
            "link_settings": {"browser_storage_strategies": ["local_storage", "BAD_UPPER", "indexed_db"]},
            "passive_captcha": {"sitekey": "hcap_site_1", "rqdata": "DO_NOT_LEAK_RQDATA"},
        },
    ]

    def _eval_card(fn, c):
        try:
            return ("ok", fn(c))
        except ValueError as exc:
            return ("err", str(exc))

    rust_cards = [_eval_card(protocol_codec.normalize_card, c) for c in cards]
    rust_confirms = [protocol_codec.payment_intent_from_confirm(c) for c in confirms]
    rust_raw_confirms = [
        protocol_codec.payment_intent_from_confirm(raw, raw_json=True)
        for raw in ([json.dumps(c) for c in confirms] + ["{bad-json", "[1, 2]"])
    ]
    rust_elements = [protocol_codec.project_elements_context(e) for e in elements]
    rust_raw_elements = [
        protocol_codec.project_elements_context(raw, raw_json=True)
        for raw in ([json.dumps(e) for e in elements if isinstance(e, dict)] + ["{bad-json", "[1, 2]"])
    ]
    assert "DO_NOT_LEAK_RQDATA" not in json.dumps(rust_elements)
    assert "DO_NOT_LEAK_RQDATA" not in json.dumps(rust_raw_elements)

    # Verify CustomCheckout and HostedCheckout skip Python response.json() when response.text is present
    from types import SimpleNamespace
    from sms_tool.payment.protocol_pay_custom import CustomCheckoutProtocolClient
    from sms_tool.payment.protocol_pay_hosted import HostedCheckoutProtocolClient

    raw_elem_str = json.dumps(elements[2])

    class _NoJsonStripeHttp:
        def get(self, *_a, **_k):
            return SimpleNamespace(
                status_code=200,
                text=raw_elem_str,
                json=lambda: (_ for _ in ()).throw(
                    AssertionError("must not call response.json() on raw_json fast path")
                ),
            )

        def close(self):
            pass

    custom_client = CustomCheckoutProtocolClient(
        access_token="at_test",
        stripe_session=_NoJsonStripeHttp(),
        checkout_session=_NoJsonStripeHttp(),
    )
    ctx_state: dict[str, object] = {"amount_minor": 2000, "currency": "jpy", "publishable_key": "pk_live_test"}
    custom_client._read_elements(ctx_state)  # type: ignore[arg-type]
    assert ctx_state["customer_id"] == "cus_nested99"
    assert ctx_state["elements_session_id"] == "elements_session_123"

    hosted_client = HostedCheckoutProtocolClient(session=_NoJsonStripeHttp())
    hosted_ctx = hosted_client._request_elements_context({"key": "pk_live_test"})
    assert hosted_ctx["customer_id"] == "cus_nested99"
    assert hosted_ctx["session_id"] == "elements_session_123"

    monkeypatch.setattr(protocol_codec.card, "_NATIVE_NORMALIZE_CARD", None)
    monkeypatch.setattr(protocol_codec.checkout, "_NATIVE_PAYMENT_INTENT_FROM_CONFIRM", None)
    monkeypatch.setattr(protocol_codec.elements, "_NATIVE_PROJECT_ELEMENTS_CONTEXT", None)

    py_cards = [_eval_card(protocol_codec.normalize_card, c) for c in cards]
    py_confirms = [protocol_codec.payment_intent_from_confirm(c) for c in confirms]
    py_raw_confirms = [
        protocol_codec.payment_intent_from_confirm(raw, raw_json=True)
        for raw in ([json.dumps(c) for c in confirms] + ["{bad-json", "[1, 2]"])
    ]
    py_elements = [protocol_codec.project_elements_context(e) for e in elements]
    py_raw_elements = [
        protocol_codec.project_elements_context(raw, raw_json=True)
        for raw in ([json.dumps(e) for e in elements if isinstance(e, dict)] + ["{bad-json", "[1, 2]"])
    ]

    assert rust_cards == py_cards
    assert rust_confirms == py_confirms
    assert rust_raw_confirms == py_raw_confirms
    assert rust_elements == py_elements
    assert rust_raw_elements == py_raw_elements


def test_wave23_extract_server_parse_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    _require_native(extract_server._NATIVE_SCRUB_SECRET_TEXT, "sms_payment_rs.extract_server_parse")
    _require_native(extract_server._NATIVE_PARSE_SERVER_BODY, "sms_payment_rs.extract_server_parse")

    cdk = "cdk-live-secret-999"
    at = "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig"
    bodies = [
        (200, '{"ok": true, "pay_url": "https://checkout.stripe.com/c/pay/cs_live_1", "amount": 0, "currency": "USD"}'),
        (
            200,
            {
                "data": {"links": [{"approve_url": "https://www.paypal.com/agreements/approve?x=1"}]},
                "message": f"used {cdk}",
            },
        ),
        (
            200,
            '{"ok": false, "error": "quota exceeded for cdk-live-secret-999", "code": "cdk_exhausted", "retryable": "no"}',
        ),
        (200, "not-json-at-all"),
        (401, f'{{"detail": "invalid token {at}"}}'),
        (429, "rate limit raw text"),
        (503, None),
    ]

    rust_scrub = extract_server._scrub_secret_text(f"err {cdk} Bearer {at}", cdk=cdk, access_token=at)
    rust_parsed = [
        extract_server._parse_server_body("paypal", code, raw, cdk=cdk, access_token=at) for code, raw in bodies
    ]
    assert cdk not in json.dumps(rust_parsed)
    assert at not in json.dumps(rust_parsed)

    monkeypatch.setattr(extract_server, "_NATIVE_SCRUB_SECRET_TEXT", None)
    monkeypatch.setattr(extract_server, "_NATIVE_PARSE_SERVER_BODY", None)

    py_scrub = extract_server._scrub_secret_text(f"err {cdk} Bearer {at}", cdk=cdk, access_token=at)
    py_parsed = [
        extract_server._parse_server_body("paypal", code, raw, cdk=cdk, access_token=at) for code, raw in bodies
    ]

    assert rust_scrub == py_scrub
    assert rust_parsed == py_parsed


def test_wave23_auth_headers_and_fingerprint_validator_match_python_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_native(auth_headers._NATIVE_EXTRACT_CHATGPT_CLIENT_VERSION, "sms_kernel_rs.auth_headers")
    _require_native(auth_headers._NATIVE_VALIDATE_PROTOCOL_FINGERPRINT, "sms_kernel_rs.auth_headers")

    padding = "<div>" + ("a" * 64_000) + "</div>"
    docs = [
        None,
        "",
        padding + '<html data-seq="26.1208.54321"></html>',
        padding + '<script>window.__BOOT={"clientVersion": "26.1209.10001"};</script>',
        padding + '<body data-build="prod-9f8e7d6c5b"></body>',
        padding,
    ]

    fps = []
    for name in ("firefox155", "chrome152", "chrome150", "safari270", "safari18_0_ios"):
        auth_headers.set_auth_fingerprint(name)
        auth_headers.set_fingerprint_geo("JP")
        auth_headers.set_fingerprint_device(f"w23-{name}")
        fps.append(auth_headers.sentinel_fingerprint())
    bad_ios = dict(fps[-1], screen="2560x1080", device_pixel_ratio=1.0, max_touch_points=0, navigator_platform="Win32")
    bad_locale = dict(fps[0], lang="ja-JP", lang_full="en-US,en;q=0.9", timezone="JST", timezone_offset_minutes=-9999)
    bad_types = dict(fps[0], screen="badscreen", max_touch_points="nan_touch", device_pixel_ratio="nan_dpr")
    all_fps = [*fps, bad_ios, bad_locale, bad_types]

    rust_versions = [auth_headers._extract_chatgpt_client_version(d) for d in docs]
    rust_issues = [auth_headers.validate_protocol_fingerprint(fp) for fp in all_fps]
    rust_direct_issues = [fingerprint_profiles.validate_protocol_fingerprint(fp) for fp in all_fps]
    assert rust_issues == rust_direct_issues

    monkeypatch.setattr(auth_headers, "_NATIVE_EXTRACT_CHATGPT_CLIENT_VERSION", None)
    monkeypatch.setattr(auth_headers, "_NATIVE_VALIDATE_PROTOCOL_FINGERPRINT", None)
    monkeypatch.setattr(fingerprint_profiles, "_NATIVE_VALIDATE_PROTOCOL_FINGERPRINT", None)

    py_versions = [auth_headers._extract_chatgpt_client_version(d) for d in docs]
    py_issues = [auth_headers.validate_protocol_fingerprint(fp) for fp in all_fps]

    assert rust_versions == py_versions
    assert rust_issues == py_issues
