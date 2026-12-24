from sms_tool.payment.flow import payment_flow_profile


class TestPaymentFlowProfileTests:
    def test_gopay_profile_covers_promotion_and_approve(self):
        profile = payment_flow_profile("gopay")
        assert profile.key == "wallet_redirect"
        assert "promotion" in profile.stages
        assert "approve" in profile.stages

    def test_config_can_replace_profile_stages(self):
        profile = payment_flow_profile(
            "paypal",
            {
                "flow_profile": "checkout_only",
                "stages": ["auth_gate", "checkout", "artifact"],
            },
        )
        assert profile.key == "checkout_only"
        assert profile.stages == ("auth_gate", "checkout", "artifact")


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
