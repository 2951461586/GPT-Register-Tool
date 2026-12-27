"""Opt-in recovery for `invalid_auth_step` on `/email-verification` + post-AT password set."""

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

import pytest

from sms_tool import auth_flow
from sms_tool.config.schema import ConfigError, validate_config
from sms_tool.registration.account_creation import _email_otp_send_url
from sms_tool.registration.handlers import RegistrationAbort, RegistrationEmailWorkflow
from sms_tool.registration.runtime import RegistrationRuntimeState

_URL = "https://auth.openai.com/email-verification"


def _state(**over):
    values = dict(
        username="lane@example.test",
        password="StrongPass123!",
        auth_base="https://auth.openai.com",
        chat_base="https://chatgpt.com",
        registration_mode="password",
        signup_state={"url": _URL, "attempt": "a1", "status": 200, "password_fallback": True},
        reg_data={"error": {"code": "invalid_auth_step", "message": "Invalid authorization step."}},
        reg_response=SimpleNamespace(status_code=400, text=""),
        session=object(),
        base_headers={},
        password_unknown=False,
        email_cfg={"otp_timeout": 120},
    )
    values.update(over)
    return RegistrationRuntimeState(**values)


def _workflow(state, config=None):
    w: Any = object.__new__(RegistrationEmailWorkflow)
    w.config = {"registration": config or {}}
    w.runtime = state
    w.persistence = SimpleNamespace(upsert_account=Mock(return_value=True), clear_checkpoint=Mock())
    w.post_process_result = None
    w.machine = Mock()
    w._issue_sentinel = Mock(return_value=SimpleNamespace(token="T", so_token="S"))
    w._operations = SimpleNamespace(
        _email_otp_send_url=_email_otp_send_url,
        _mailbox_snapshot=lambda m: {"email": getattr(m, "email", "")} if m else {},
        SyntheticResponse=lambda status, body, url="": SimpleNamespace(status_code=status, json=lambda: body, url=url),
        _follow_continue_url=Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {})),
        _fetch_client_auth_session_dump=Mock(return_value={}),
        _json_or_raw=lambda resp: resp.json(),
        request_with_retry=Mock(
            return_value=SimpleNamespace(
                status_code=400,
                json=lambda: {"error": {"code": "invalid_auth_step", "message": "Invalid authorization step."}},
            )
        ),
        _auth_request_headers=Mock(return_value={}),
        auth_impersonate=Mock(return_value=""),
        _sanitize_text=str,
        _is_signup_password_step=auth_flow._is_signup_password_step,
        _is_existing_login_redirect=auth_flow._is_existing_login_redirect,
        _prime_create_account_password_page_enabled=Mock(return_value=False),
        _prime_create_account_password_page=Mock(),
        _registration_outcome=Mock(return_value=(True, "", "")),
        _oauth_result_summary=Mock(return_value={}),
        _timing_summary=Mock(return_value={}),
        _retain_registration_checkpoint=Mock(return_value=False),
    )
    return w


@pytest.mark.parametrize("cfg", [{}, {"password_step_otp_fallback": False}, {"password_step_otp_fallback": "false"}])
def test_default_off_still_aborts_without_burning_otp(cfg):
    state = _state()
    w = _workflow(state, cfg)
    w._operations.request_with_retry.return_value = w._operations.request_with_retry.return_value

    with pytest.raises(RegistrationAbort, match="password_step_unconfirmed:invalid_auth_step"):
        w.user_register()

    assert state.password_fallback_after_otp is False
    assert state.registration_mode == "password"


def test_opt_in_switches_to_passwordless_and_clears_password_lane_gate():
    state = _state()
    w = _workflow(state, {"password_step_otp_fallback": True})
    # `_post_user_register` uses request_with_retry response body:
    resp = SimpleNamespace(
        status_code=400,
        json=lambda: {"error": {"code": "invalid_auth_step", "message": "Invalid authorization step."}},
    )
    w._operations.request_with_retry.return_value = resp

    w.user_register()

    assert state.registration_mode == "passwordless"
    assert state.password_fallback_after_otp is True
    assert state.signup_state["password_fallback"] is False
    assert state.reg_data["mode"] == "passwordless_signup"
    assert w._password_lane_active() is False


def test_fallback_lane_explicitly_sends_passwordless_otp_instead_of_assumed_pre_sent():
    state = _state(registration_mode="passwordless", password_fallback_after_otp=True)
    state.signup_state["password_fallback"] = False
    state.reg_data = {"mode": "passwordless_signup"}
    w = _workflow(state)
    sent_resp = SimpleNamespace(status_code=200, json=lambda: {"oai-client-auth-session": {}})
    w._operations.request_with_retry.return_value = sent_resp
    w._operations.openai_auth_headers = Mock(return_value={})
    w._operations.auth_impersonate = Mock(return_value="")
    w._operations.otp_poll = SimpleNamespace(subject_keywords="OpenAI")

    w.send_email_otp()

    post_urls = [c.args[2] for c in w._operations.request_with_retry.call_args_list if c.args[1] == "post"]
    assert any(url.endswith("/api/accounts/passwordless/send-otp") for url in post_urls)
    assert state.otp_issued_after > 0


def test_password_set_after_fallback_success_returns_password():
    state = _state(password_fallback_after_otp=True, success=True, existing_account=False)
    w = _workflow(state)
    with patch(
        "sms_tool.accounts.password_set.set_account_password_one", return_value={"ok": True, "mode": "reset"}
    ) as fn:
        from sms_tool.registration.finalize import _set_password_after_otp_fallback

        pw = _set_password_after_otp_fallback(w)
    assert pw == "StrongPass123!"
    assert fn.call_args.kwargs["password"] == "StrongPass123!"


def test_password_set_after_fallback_failure_reports_warning_and_empty_password():
    state = _state(password_fallback_after_otp=True, success=True, existing_account=False, password="")
    w = _workflow(state)
    with patch(
        "sms_tool.accounts.password_set.set_account_password_one", return_value={"ok": False, "error": "otp_timeout"}
    ):
        from sms_tool.registration.finalize import _set_password_after_otp_fallback

        pw = _set_password_after_otp_fallback(w)
    assert pw == ""
    assert "password_set_after_fallback_failed:otp_timeout" in state.registration_warning


def test_password_set_after_fallback_skipped_when_not_applicable():
    for over in [
        {"password_fallback_after_otp": False, "success": True},
        {"password_fallback_after_otp": True, "success": False},
        {"password_fallback_after_otp": True, "success": True, "existing_account": True},
    ]:
        state = _state(**over)
        w = _workflow(state)
        with patch("sms_tool.accounts.password_set.set_account_password_one") as fn:
            from sms_tool.registration.finalize import _set_password_after_otp_fallback

            assert _set_password_after_otp_fallback(w) == ""
            fn.assert_not_called()


def test_finalize_updates_runtime_password_without_checkpoint_upsert():
    from sms_tool.registration.finalize import finalize

    state = _state(password_fallback_after_otp=True, success=True, existing_account=False)
    w = _workflow(state)
    w.proxy_metadata = {}
    w.r._retain_registration_checkpoint = Mock(return_value=False)
    w.machine.snapshot = Mock(return_value={})
    w._persist_checkpoint = Mock()
    w.post_process_result = None
    w.persistence.upsert_account = Mock(return_value=True)
    with (
        patch("sms_tool.accounts.password_set.set_account_password_one", return_value={"ok": True, "mode": "reset"}),
        patch("sms_tool.registration.finalize.current_auth_fingerprint", return_value={}),
        patch("sms_tool.registration.finalize._token_telemetry") as telemetry,
        patch("sms_tool.accounts.account_identity.create_registration_identity", return_value={}),
        patch("sms_tool.accounts.account_identity.complete_registration_identity", return_value={}),
        patch("sms_tool.registration.finalize.collect_codex_oauth_tokens", return_value={}),
    ):
        telemetry.access_token_telemetry.return_value = {}
        w.persistence.update_account_password = Mock(return_value=True)
        result = finalize(w)

    assert state.password == "StrongPass123!"
    assert state.password_unknown is False
    assert result["password"] == "StrongPass123!"
    w.persistence.upsert_account.assert_not_called()


def test_schema_validates_password_step_otp_fallback_boolean():
    base_chatgpt = {"auth_base_url": "https://auth.openai.com", "chat_base_url": "https://chatgpt.com"}
    with pytest.raises(ConfigError, match="registration.password_step_otp_fallback must be a boolean"):
        validate_config({"chatgpt": base_chatgpt, "registration": {"password_step_otp_fallback": "yes"}})
    validate_config({"chatgpt": base_chatgpt, "registration": {"password_step_otp_fallback": True}})
