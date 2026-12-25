"""Tests for browser302 AT-probe retry dedup, provider error classes and progress labels."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

from sms_tool.registration import concurrency, progress as progress_mod
from sms_tool.registration_drivers.base import BrowserRegistrationError
from sms_tool.registration_drivers.browser_flow import orchestrator, session as session_mod


def test_browser_access_token_probe_retries_zero_disables_inner_retry():
    browser = MagicMock()
    browser.fetch_json.side_effect = RuntimeError("Timeout exceeded")
    result = session_mod._browser_access_token_probe(browser, {"access_token": "at"}, timeout=5, retries=0)
    assert browser.fetch_json.call_count == 1
    assert result["status_code"] == 0


def test_probe_browser_registration_token_single_layer_and_default_15s_budget():
    captured = {}

    def fake_outer(_at, _ab, **kwargs):
        captured.update(kwargs)
        kwargs["probe_fn"]({"access_token": "at"})
        return {"status_code": 200}

    browser = MagicMock()
    with (
        patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 200}) as inner,
        patch.object(orchestrator.registration_outcome, "_probe_registration_access_token", side_effect=fake_outer),
        patch.object(orchestrator.registration_outcome, "_registration_outcome", return_value=(True, "", "")),
    ):
        orchestrator._probe_browser_registration_token(
            browser,
            "at",
            {},
            proxy="http://proxy",
            config={"registration": {}},
            enroll_2fa=True,
            probe_fn=None,
            timeout=90,
        )
    assert inner.call_count == 1
    assert inner.call_args.kwargs["retries"] == 0
    assert captured["cfg"]["registration"]["at_probe_timeout_seconds"] == 15
    assert captured["sleep_fn"] is not time.sleep

    # Explicit operator timeout still wins.
    with (
        patch.object(
            orchestrator.registration_outcome,
            "_probe_registration_access_token",
            side_effect=lambda _at, _ab, **kw: (captured.update(kw), {"status_code": 200})[1],
        ),
        patch.object(orchestrator.registration_outcome, "_registration_outcome", return_value=(True, "", "")),
    ):
        orchestrator._probe_browser_registration_token(
            browser,
            "at",
            {},
            proxy=None,
            config={"registration": {"at_probe_timeout_seconds": 25}},
            enroll_2fa=True,
            probe_fn=None,
            timeout=90,
        )
    assert captured["cfg"]["registration"]["at_probe_timeout_seconds"] == 25


class _Mailbox:
    email = "a@example.test"


def _browser_error_result(exc: BrowserRegistrationError):
    machine = MagicMock()
    machine.state = "running"
    return orchestrator._handle_browser_registration_error(
        exc,
        machine=machine,
        page=None,
        driver_name="browser302",
        email="a@example.test",
        mailbox=_Mailbox(),
        proxy_metadata=None,
        geo_audit={},
        diagnostics={},
    )


def test_provider_session_create_errors_not_network_retry_and_no_mailbox_cooldown():
    from sms_tool.registration.policy import registration_retry_decision

    for detail in ("DYNAMIC_TRAFFIC_EXHAUSTED", "http_401", "http_402"):
        out = _browser_error_result(BrowserRegistrationError("browser302_session_create_failed", detail))
        assert out["failure_class"] == "configuration"
        assert out["retryable"] is False
        assert out["retry_disposition"] == "none"
        assert registration_retry_decision(out["error"], failure_class=out["failure_class"]).guard_action == "none"

    rl = _browser_error_result(BrowserRegistrationError("browser302_session_create_failed", "http_429"))
    assert rl["failure_class"] == "rate_limit"
    assert rl["retry_disposition"] == "cooldown"

    transient = _browser_error_result(BrowserRegistrationError("browser302_api_error", "RequestsError"))
    assert transient["failure_class"] == "network" and transient["retryable"] is True


def test_new_observability_labels_are_ungated_and_keep_stage_lease():
    for name in ("browser_session_open", "browser_navigate", "browser_signup_ready", "browser_email_fill"):
        assert concurrency.registration_stage_group(name) == ""

    cfg = {"registration": {"stage_concurrency": {"browser_slot": 2, "cross_process": False}}}
    with patch.object(concurrency, "CFG", cfg), patch.object(concurrency, "_stage_gates", {}):
        lease = concurrency.acquire_registration_stage("browser_slot")
        assert lease is not None
        p = progress_mod.RegistrationProgress("a@example.test")
        p._lease = lease
        try:
            for name in ("browser_session_open", "browser_navigate", "browser_signup_ready", "browser_email_fill"):
                p.enter_stage_gate(name)
                assert p._lease is lease and not lease.released
        finally:
            p.release_stage_gate()
