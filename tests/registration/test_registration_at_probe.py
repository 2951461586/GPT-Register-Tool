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
