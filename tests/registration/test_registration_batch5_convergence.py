"""Batch 5 structural convergence guards."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from sms_tool import auth_flow as auth_flow_pkg
from sms_tool.auth_flow import deps as auth_deps, otp as auth_otp
from sms_tool.registration import account_creation, concurrency, protocol_helpers
from sms_tool.transport import backoff, http_utils


def test_coupled_directory_back_edges_are_gone():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import import_layer_ratchet

    counts = import_layer_ratchet.analyze().pair_counts()
    assert counts.get("sms_tool/auth_flow -> sms_tool/registration", 0) == 0
    assert counts.get("sms_tool/browser -> sms_tool/registration_drivers", 0) == 0
    # Both mutual directory pairs eliminated (only one direction remains for each).
    assert counts.get("sms_tool/registration -> sms_tool/auth_flow", 0) > 0
    assert counts.get("sms_tool/registration_drivers -> sms_tool/browser", 0) > 0


def test_safe_int_copies_cannot_drift():
    for value in (None, 0, 1, -4, True, False, "42", "bad", 2.9, [], {}):
        for default in (0, 7):
            assert auth_otp._safe_int(value, default) == protocol_helpers._safe_int(value, default)


def test_email_otp_validate_has_one_wire_owner():
    assert account_creation._validate_email_otp is http_utils.validate_email_otp
    assert auth_deps._validate_email_otp is http_utils.validate_email_otp
    assert auth_flow_pkg._validate_email_otp is http_utils.validate_email_otp


def test_rate_limit_state_shared_between_auth_deps_and_registration_concurrency():
    backoff.clear_rate_limit()
    concurrency.clear_registration_rate_limit()
    try:
        auth_deps.mark_registration_rate_limited(60)
        assert concurrency.registration_rate_limit_remaining() > 50
        concurrency.mark_registration_rate_limited(90)
        assert backoff.rate_limit_remaining() > 80
        concurrency.clear_registration_rate_limit()
        assert concurrency.registration_rate_limit_remaining() == 0
    finally:
        backoff.clear_rate_limit()


def test_browser_run_email_applies_post_process_result_at_driver_boundary():
    from sms_tool.registration import orchestrator

    seen = []

    def post(result):
        seen.append(result)
        return {**result, "post_processed": True}

    with (
        patch.object(orchestrator, "validate_registration_driver_config", return_value=None),
        patch(
            "sms_tool.registration_drivers.playwright.run_browser_registration",
            return_value={"success": True},
        ),
    ):
        out = orchestrator.run_email(
            mailbox=SimpleNamespace(email="a@example.test"),
            registration_driver="playwright",
            batch_id="b-1",
            post_process_result=post,
        )
    assert out["success"] is True and out["post_processed"] is True and out["batch_id"] == "b-1"
    assert len(seen) == 1
