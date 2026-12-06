"""Direct stage-contract tests for ``RegistrationEmailWorkflow.probe_access_token``.

This stage was the only one of the 12 ``run()`` stages with **zero** direct
tests (coverage came only from full-run integration tests). The contract it must
hold, pinned here:

- no access token → the stage is a no-op (no probe, no checkpoint);
- probe HTTP 200 → checkpoint state ``at_probe_complete``;
- any other outcome → checkpoint state ``at_probe_transport_unknown`` (the
  "transport unknown" bucket stays resumable, it is NOT a terminal failure);
- the probe receives the workflow's proxy and config.
"""

from unittest.mock import Mock

import pytest

from sms_tool.registration.handlers import RegistrationEmailWorkflow
from sms_tool.registration.state import RegistrationStateMachine
from sms_tool.registration import orchestrator as registration
from unittest.mock import patch


def _workflow():
    return RegistrationEmailWorkflow(RegistrationStateMachine(lambda *_: None), operations=Mock())


def test_no_access_token_is_a_noop():
    workflow = _workflow()
    workflow.runtime.access_token = ""
    workflow._persist_checkpoint = Mock()
    workflow.probe_access_token()
    workflow.r._probe_registration_access_token.assert_not_called()
    workflow._persist_checkpoint.assert_not_called()


def test_http_200_marks_probe_complete():
    workflow = _workflow()
    workflow.runtime.access_token = "tok-abc"
    workflow.runtime.auth_body = {"k": "v"}
    workflow.runtime.proxy = "http://proxy"
    workflow.r._probe_registration_access_token.return_value = {"status_code": 200}
    workflow._persist_checkpoint = Mock()
    workflow.probe_access_token()
    workflow.r._probe_registration_access_token.assert_called_once_with(
        "tok-abc", {"k": "v"}, proxy="http://proxy", cfg=workflow.config
    )
    workflow._persist_checkpoint.assert_called_once_with("at_probe_complete")
    assert workflow.runtime.at_probe == {"status_code": 200}


@pytest.mark.parametrize("status", [401, 403, 0, None])
def test_non_200_marks_transport_unknown(status):
    workflow = _workflow()
    workflow.runtime.access_token = "tok-abc"
    workflow.runtime.auth_body = {}
    workflow.runtime.proxy = ""
    workflow.r._probe_registration_access_token.return_value = {"status_code": status}
    workflow._persist_checkpoint = Mock()
    workflow.probe_access_token()
    workflow._persist_checkpoint.assert_called_once_with("at_probe_transport_unknown")


def test_bound_facade_probe_preserves_patch_scope_and_unknown_checkpoint():
    with patch.object(registration, "_probe_registration_access_token", return_value={"status_code": 503}) as probe:
        operations = registration._email_registration_operations()
    workflow = RegistrationEmailWorkflow(RegistrationStateMachine(lambda *_: None), operations=operations)
    workflow.runtime.access_token = "test-token"
    workflow.runtime.auth_body = {}
    workflow.runtime.proxy = "http://proxy.invalid:8080"
    workflow._persist_checkpoint = Mock()
    workflow.probe_access_token()
    probe.assert_called_once_with("test-token", {}, proxy="http://proxy.invalid:8080", cfg=workflow.config)
    workflow._persist_checkpoint.assert_called_once_with("at_probe_transport_unknown")


def test_probe_account_liveness_reuses_warm_session():
    from types import SimpleNamespace

    from sms_tool.accounts import account_liveness

    calls: list[dict] = []

    class FakeWarmSession:
        proxies = {"http": "http://proxy.invalid:8080", "https": "http://proxy.invalid:8080"}

        def get(self, url, **kwargs):
            calls.append({"url": url, "kwargs": kwargs})
            return SimpleNamespace(
                status_code=200,
                text='{"plan_type":"free"}',
                headers={},
                json=lambda: {"plan_type": "free"},
            )

    with patch.object(account_liveness.curl_requests, "get", side_effect=AssertionError("must reuse warm session")):
        result = account_liveness.probe_account_liveness(
            {"access_token": "tok-warm"},
            proxy="http://proxy.invalid:8080",
            session=FakeWarmSession(),
        )
    assert result["status_code"] == 200
    assert len(calls) == 1
    assert "proxies" not in calls[0]["kwargs"]


def test_probe_registration_access_token_reuses_session_and_cancels_sleep():
    import time
    from sms_tool.accounts import account_liveness
    from sms_tool.registration import cancel, outcome

    seen_sessions: list[object] = []

    def fake_liveness(token, **kwargs):
        seen_sessions.append(kwargs.get("session"))
        if len(seen_sessions) == 1:
            return {"ok": False, "status_code": 0, "status": "probe_transport_error", "error": "reset"}
        return {"ok": True, "status_code": 200, "status": "alive"}

    warm = object()
    with patch.object(outcome, "probe_account_liveness", side_effect=fake_liveness):
        result = outcome._probe_registration_access_token(
            "tok-warm",
            {},
            proxy="http://proxy.invalid:8080",
            cfg={},
            probe_fn=outcome.probe_account_liveness,
            sleep_fn=lambda _s: None,
            session=warm,
        )
    assert result["status_code"] == 200
    # Round 1 attempt 1 reuses warm session; retry drops it (fresh socket); round 2 keeps fresh socket.
    assert seen_sessions == [warm, None, None]

    # Default sleep is cancellable and raises RegistrationCancelled promptly.
    cancel.clear_registration_cancel()
    try:
        cancel.request_registration_cancel()
        t0 = time.monotonic()
        with pytest.raises(cancel.RegistrationCancelled):
            outcome._cancellable_probe_sleep(5.0)
        assert time.monotonic() - t0 < 1.0
    finally:
        cancel.clear_registration_cancel()
    assert account_liveness is not None


def test_orchestrator_probe_reuses_warm_session_and_retries_same_proxy_on_curl_35():
    from sms_tool.accounts import account_liveness

    seen_calls: list[tuple[object, object]] = []

    def fake_liveness(_account, proxy=None, timeout=30, *, session=None):
        seen_calls.append((proxy, session))
        if len(seen_calls) == 1:
            return {
                "ok": False,
                "status_code": 0,
                "status": "unknown",
                "error": "Failed to perform, curl: (35) Recv failure: Connection was reset",
            }
        return {"ok": True, "status_code": 200, "status": "active"}

    warm = object()
    sticky_proxy = "http://demo_user_1-country-us:secret@gate.example.invalid:2000"
    with (
        patch.object(account_liveness, "probe_account_liveness", side_effect=fake_liveness),
        patch.object(registration.time, "sleep"),
    ):
        result = registration._probe_registration_access_token(
            "tok-rola",
            {},
            proxy=sticky_proxy,
            cfg={"registration": {"at_stability_probe_count": 2, "at_stability_probe_delay_seconds": 0}},
            session=warm,
        )

    assert result["status_code"] == 200
    assert result["stability_status_codes"] == [200, 200]
    assert seen_calls == [
        (sticky_proxy, warm),
        (sticky_proxy, None),
        (sticky_proxy, None),
    ]


def test_probe_curl_35_retries_same_proxy_first_then_rotates_if_still_failing():
    from sms_tool.registration import outcome

    seen_proxies: list[str] = []

    def fake_probe(_account, *, proxy=None, timeout=30):
        seen_proxies.append(str(proxy or ""))
        if len(seen_proxies) <= 2:
            return {
                "ok": False,
                "status_code": 0,
                "status": "unknown",
                "error": "curl: (35) TLS connect error: Connection was reset",
            }
        return {"ok": True, "status_code": 200, "status": "active"}

    sample = "http://user-demo_9061-region-us-sess-755229-sessTime-10:secret@gate-us.ipoasis.com:8668"
    result = outcome._probe_registration_access_token(
        "tok-fallback",
        {},
        proxy=sample,
        cfg={"registration": {"at_stability_probe_count": 1}},
        probe_fn=fake_probe,
        stage_fn=lambda _s: None,
        sleep_fn=lambda _s: None,
    )

    assert result["status_code"] == 200
    assert len(seen_proxies) == 3
    assert seen_proxies[0] == sample
    assert seen_proxies[1] == sample
    assert seen_proxies[2] != sample


def test_probe_curl_35_does_not_repeat_third_call_on_non_rotatable_proxy():
    from sms_tool.registration import outcome

    calls = 0

    def fake_probe(_account, *, proxy=None, timeout=30):
        nonlocal calls
        calls += 1
        return {
            "ok": False,
            "status_code": 0,
            "status": "unknown",
            "error": "curl: (35) Recv failure: Connection was reset",
        }

    result = outcome._probe_registration_access_token(
        "tok-static",
        {},
        proxy="http://proxy.example.invalid:8080",
        cfg={"registration": {"at_stability_probe_count": 1}},
        probe_fn=fake_probe,
        stage_fn=lambda _s: None,
        sleep_fn=lambda _s: None,
    )

    assert result["status_code"] == 0
    assert calls == 2
