from sms_tool.payment.executor import PaymentExecutionRequest, PaymentFlowExecutor
from sms_tool.payment.routing import PaymentRoutePlan


class TestPaymentFlowExecutorTests:
    def test_unknown_post_side_effect_result_is_not_retryable(self):
        executor = PaymentFlowExecutor(
            lambda _request: {
                "ok": False,
                "status": "unknown",
                "error": "confirmation outcome unknown",
                "error_stage": "confirm",
                "retryable": True,
                "side_effect_started": True,
            }
        )
        result = executor.run(
            PaymentExecutionRequest(
                payment_method="gopay",
                access_token="token",
                route_plan=PaymentRoutePlan.empty("gopay"),
                auth_context={},
                runtime_config={},
                options={},
            )
        )
        assert result["manager_state"] == "unknown"
        assert result["requires_reconciliation"]
        assert not result["retryable"]

    def test_adapter_error_code_survives_normalization(self):
        executor = PaymentFlowExecutor(
            lambda _request: {
                "ok": False,
                "error": "not available",
                "error_code": "method_not_available",
            }
        )
        result = executor.run(
            PaymentExecutionRequest(
                payment_method="upi",
                access_token="token",
                route_plan=PaymentRoutePlan.empty("upi"),
                auth_context={},
                runtime_config={},
                options={},
            )
        )
        assert result["error_code"] == "method_not_available"


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
