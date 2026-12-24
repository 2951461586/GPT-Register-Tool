import pytest

from sms_tool.payment.checkout_contract import (
    CheckoutContractError,
    CheckoutRequestContract,
    CheckoutSessionContract,
    StripeCapabilityEvidence,
)


class TestCheckoutContractTests:
    def test_gopay_checkout_and_stripe_init_contract(self):
        contract = CheckoutRequestContract.for_payment_method("gopay")

        assert contract.billing_country == "ID"
        assert contract.currency == "IDR"
        assert contract.stripe_payment_method == "gopay"
        assert (contract.checkout_payload()) == (
            {
                "entry_point": "all_plans_pricing_modal",
                "plan_name": "chatgptplusplan",
                "billing_details": {"country": "ID", "currency": "IDR"},
                "checkout_ui_mode": "custom",
                "promo_campaign": {
                    "promo_campaign_id": "plus-1-month-free",
                    "is_coupon_from_query_param": False,
                },
            }
        )
        init = contract.stripe_init_payload("pk_live_fixture", stripe_js_id="fixture-js-id")
        assert init["browser_locale"] == "id-ID"
        assert init["browser_timezone"] == "Asia/Jakarta"
        assert init["elements_session_client[stripe_js_id]"] == "fixture-js-id"

    def test_checkout_response_accepts_current_session_id_shapes(self):
        session = CheckoutSessionContract.from_payload(
            {"checkout_session_id": "oaics_fixture", "publishable_key": "pk_live_fixture"},
            billing_country="PH",
        )
        assert session.checkout_session_id == "oaics_fixture"
        assert session.processor_entity == "openai_ie"

    def test_stripe_capability_collects_nested_and_custom_methods(self):
        evidence = StripeCapabilityEvidence.from_payload(
            {
                "elements_options": {"amount": 0, "currency": "idr", "payment_method_types": ["card", "gopay"]},
                "ordered_payment_method_types": ["gopay", "card"],
                "custom_payment_methods": [{"type": "gcash"}],
            }
        )
        assert evidence.amount_minor == 0
        assert evidence.currency == "IDR"
        assert evidence.payment_method_types == ("card", "gopay", "gcash")
        assert evidence.classification_for("gopay") == ("eligible", True)

    def test_contract_rejects_invalid_country_before_network(self):
        with pytest.raises(CheckoutContractError):
            CheckoutRequestContract.for_payment_method("gopay", billing_country="IND")


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
