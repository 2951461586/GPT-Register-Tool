"""Pins the Stripe.js build salt to one owner and keeps the probe honest."""

from __future__ import annotations

from sms_tool.payment.protocol_pay_common import CUSTOM_PAYMENT_UA, HOSTED_PAYMENT_UA, STRIPE_JS_BUILD
from sms_tool.payment.stripe_js import check_build_drift, extract_build_salt


def test_both_user_agents_carry_the_pinned_salt():
    assert f"stripe.js/{STRIPE_JS_BUILD}" in HOSTED_PAYMENT_UA
    assert f"stripe-js-v3/{STRIPE_JS_BUILD}" in HOSTED_PAYMENT_UA
    assert f"stripe.js/{STRIPE_JS_BUILD}" in CUSTOM_PAYMENT_UA
    assert f"stripe-js-v3/{STRIPE_JS_BUILD}" in CUSTOM_PAYMENT_UA


def test_extract_build_salt_reads_the_annotation():
    bundle = 'var r=/*! STRIPE_JS_BUILD_SALT 409dbefc85*/"409dbefc85",o=/*! STRIPE_JS_BUILD_SALT 409dbefc85*/"409dbefc85b0130"'
    assert extract_build_salt(bundle) == "409dbefc85"
    assert extract_build_salt("<html>challenge</html>") == ""


def test_check_build_drift_distinguishes_drift_from_an_unparsable_bundle():
    bundle = "/*! STRIPE_JS_BUILD_SALT 0123456789*/"

    assert check_build_drift(bundle, "0123456789")["ok"] is True
    drift = check_build_drift(bundle, "aaaaaaaaaa")
    assert drift["drift"] is True and drift["ok"] is False and drift["parsed"] is True
    # A challenge page is a probe failure, not a salt change.
    unparsed = check_build_drift("<html>403</html>", "0123456789")
    assert unparsed["parsed"] is False and unparsed["drift"] is False and unparsed["ok"] is False
