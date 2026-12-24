"""Offline tests for the in-browser post-2FA relogin and token refresh."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

from sms_tool.registration_drivers.browser_flow import orchestrator, session as session_mod


def _relogin_kwargs(**overrides: Any) -> dict[str, Any]:
    page = MagicMock()
    page.url = "https://chatgpt.com/"
    browser = MagicMock()
    browser.page = page
    base: dict[str, Any] = dict(
        browser=browser,
        page=page,
        email="a@example.com",
        mailbox={"email": "a@example.com", "provider": "remail", "token": "mb-token"},
        mailbox_service=MagicMock(),
        totp_secret="BASE32SECRET",
        previous_access_token="old-at",
        device_id="dev-1",
        password="",
        proxy="http://proxy.example:8080",
        driver_name="browser302",
        chat_base="https://chatgpt.com",
        auth_base="https://auth.openai.com",
        start_url="https://chatgpt.com/auth/login",
        timeout=90,
        otp_timeout=90,
        config={"registration": {"browser_timeout_seconds": 90}},
    )
    base.update(overrides)
    return base


def test_browser_relogin_runs_inside_page_and_returns_fresh_token():
    kw = _relogin_kwargs()
    browser = kw["browser"]
    page = kw["page"]
    with (
        patch.object(orchestrator, "_goto_with_retry") as goto,
        patch.object(orchestrator.form_steps, "_maybe_accept_cookies"),
        patch.object(orchestrator.form_steps, "_fill_email") as fill_email,
        patch.object(orchestrator.page_state, "_manual_challenge", return_value=False),
        patch.object(orchestrator.page_state, "_wait_for_registration_state", side_effect=["password", "otp"]),
        patch.object(orchestrator.dom_fields, "_click_passwordless_otp", return_value=True) as click_otp,
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", return_value="123456") as poll_otp,
        patch.object(orchestrator.form_steps, "_fill_otp") as fill_otp,
        patch.object(orchestrator, "_is_totp_challenge", return_value=False),
        patch.object(orchestrator, "_wait_for_relogin_landing", return_value="totp"),
        patch.object(orchestrator, "_submit_browser_totp_challenge", return_value="authenticated") as submit_totp,
        patch.object(
            orchestrator.session,
            "_session_payload_in_page",
            return_value={"body": {"accessToken": "new-at"}, "access_token": "new-at"},
        ) as payload,
        patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 200}) as probe,
        patch.object(orchestrator, "_safe_browser_cookie_header", return_value="new-cookie"),
        patch.object(orchestrator.mailbox_pkg, "snapshot_mailbox_message") as snapshot,
    ):
        out = orchestrator._refresh_post_totp_in_browser(**kw)

    assert out == {
        "ok": True,
        "access_token": "new-at",
        "body": {"accessToken": "new-at"},
        "cookie_header": "new-cookie",
    }
    browser.context.clear_cookies.assert_called_once()
    browser.add_device_cookie.assert_called_once_with("dev-1", "https://chatgpt.com", "https://auth.openai.com")
    snapshot.assert_called_once()
    goto.assert_called_once()
    fill_email.assert_called_once_with(page, "a@example.com", config=kw["config"])
    click_otp.assert_called_once_with(page)
    assert poll_otp.call_args.kwargs["subject_keyword"] == "verification code|login code"
    fill_otp.assert_called_once_with(page, "123456")
    submit_totp.assert_called_once()
    assert submit_totp.call_args.args[2] == "BASE32SECRET"
    payload.assert_called_once()
    assert probe.call_args.args[1]["access_token"] == "new-at"


def test_browser_relogin_rejects_stale_echoed_token_and_probe_failure():
    kw = _relogin_kwargs()
    with (
        patch.object(orchestrator, "_goto_with_retry"),
        patch.object(orchestrator.form_steps, "_maybe_accept_cookies"),
        patch.object(orchestrator.form_steps, "_fill_email"),
        patch.object(orchestrator.page_state, "_manual_challenge", return_value=False),
        patch.object(orchestrator.page_state, "_wait_for_registration_state", return_value="otp"),
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", return_value="123456"),
        patch.object(orchestrator.form_steps, "_fill_otp"),
        patch.object(orchestrator, "_is_totp_challenge", return_value=False),
        patch.object(orchestrator, "_wait_for_relogin_landing", return_value="authenticated"),
        patch.object(orchestrator.decisions, "needs_chat_base_navigation", return_value=False),
        patch.object(
            orchestrator.session,
            "_session_payload_in_page",
            return_value={"body": {"accessToken": "old-at"}, "access_token": "old-at"},
        ),
    ):
        out = orchestrator._refresh_post_totp_in_browser(**kw)
    assert out["ok"] is False and out["error"] == "twofa_refresh_stale_token"

    with (
        patch.object(orchestrator, "_goto_with_retry"),
        patch.object(orchestrator.form_steps, "_maybe_accept_cookies"),
        patch.object(orchestrator.form_steps, "_fill_email"),
        patch.object(orchestrator.page_state, "_manual_challenge", return_value=False),
        patch.object(orchestrator.page_state, "_wait_for_registration_state", return_value="otp"),
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", return_value="123456"),
        patch.object(orchestrator.form_steps, "_fill_otp"),
        patch.object(orchestrator, "_is_totp_challenge", return_value=False),
        patch.object(orchestrator, "_wait_for_relogin_landing", return_value="authenticated"),
        patch.object(orchestrator.decisions, "needs_chat_base_navigation", return_value=False),
        patch.object(
            orchestrator.session,
            "_session_payload_in_page",
            return_value={"body": {"accessToken": "new-at"}, "access_token": "new-at"},
        ),
        patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 401}),
        patch.object(orchestrator, "_safe_browser_cookie_header", return_value="cookie"),
    ):
        out = orchestrator._refresh_post_totp_in_browser(**kw)
    assert out["ok"] is False and out["error"] == "twofa_refresh_probe_failed_401"


def test_browser_relogin_reports_otp_timeout_without_using_local_http():
    kw = _relogin_kwargs()
    with (
        patch.object(orchestrator, "_goto_with_retry"),
        patch.object(orchestrator.form_steps, "_maybe_accept_cookies"),
        patch.object(orchestrator.form_steps, "_fill_email"),
        patch.object(orchestrator.page_state, "_manual_challenge", return_value=False),
        patch.object(orchestrator.page_state, "_wait_for_registration_state", return_value="otp"),
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", return_value=None),
        patch.object(orchestrator, "_is_totp_challenge", return_value=False),
        patch.object(session_mod, "relogin_chatgpt_email_account", create=True) as local_relogin,
    ):
        out = orchestrator._refresh_post_totp_in_browser(**kw)
    assert out["ok"] is False and out["error"] == "twofa_refresh_otp_timeout"
    local_relogin.assert_not_called()


def test_is_totp_challenge_reads_page_marker():
    page = MagicMock()
    page.evaluate.return_value = True
    assert orchestrator._is_totp_challenge(page) is True
    page.evaluate.assert_called_once()
    page.evaluate.return_value = False
    assert orchestrator._is_totp_challenge(page) is False


def test_session_payload_in_page_fetches_through_the_page():
    page = MagicMock()
    page.evaluate.return_value = {"status": 200, "body": {"accessToken": "new-at", "idToken": "id"}}
    out = session_mod._session_payload_in_page(page, "https://chatgpt.com/", "a@example.com", timeout_seconds=2)
    assert out["access_token"] == "new-at"
    script, args = page.evaluate.call_args.args
    assert 'credentials: "include"' in script
    assert args["url"] == "https://chatgpt.com/api/auth/session"


def test_submit_browser_totp_challenge_fills_current_code():
    page = MagicMock()
    with (
        patch.object(session_mod, "_totp_now", return_value="654321"),
        patch.object(orchestrator.form_steps, "_fill_otp") as fill_otp,
        patch.object(orchestrator, "_wait_for_relogin_landing", return_value="authenticated"),
    ):
        out = orchestrator._submit_browser_totp_challenge(page, MagicMock(), "SECRET", 20, {})
    assert out == "authenticated"
    fill_otp.assert_called_once_with(page, "654321")


def test_apply_post_totp_token_refresh_uses_browser_relogin():
    browser = MagicMock()
    browser.cookie_header.return_value = "old-cookie"
    page = MagicMock()
    mailbox_service = MagicMock()
    with patch.object(
        orchestrator,
        "_refresh_post_totp_in_browser",
        return_value={
            "ok": True,
            "access_token": "new-at",
            "body": {"accessToken": "new-at"},
            "cookie_header": "new-c",
        },
    ) as refresh:
        at, body, ch, warn = orchestrator._apply_post_totp_token_refresh(
            browser=browser,
            page=page,
            success=True,
            totp_secret="S",
            access_token="old-at",
            auth_body={"accessToken": "old-at"},
            warning="",
            email="a@example.com",
            mailbox=object(),
            mailbox_service=mailbox_service,
            password=None,
            password_used=False,
            device_id="dev-1",
            proxy=None,
            driver_name="browser302",
            chat_base="https://chatgpt.com",
            auth_base="https://auth.openai.com",
            start_url="https://chatgpt.com/auth/login",
            config={},
            timeout=60,
            otp_timeout=90,
        )
    assert (at, body["accessToken"], ch, warn) == ("new-at", "new-at", "new-c", "")
    kwargs = refresh.call_args.kwargs
    assert kwargs["page"] is page
    assert kwargs["mailbox_service"] is mailbox_service
    assert kwargs["driver_name"] == "browser302"
    assert kwargs["start_url"] == "https://chatgpt.com/auth/login"


def test_apply_post_totp_token_refresh_falls_back_without_reading_closed_cookies():
    browser = MagicMock()
    browser.cookie_header.side_effect = AssertionError("must not read closed cookies")
    with (
        patch.object(
            orchestrator,
            "_refresh_post_totp_in_browser",
            return_value={"ok": False, "error": "twofa_refresh_otp_timeout"},
        ),
        patch.object(orchestrator, "_safe_browser_cookie_header", return_value=""),
    ):
        at, body, ch, warn = orchestrator._apply_post_totp_token_refresh(
            browser=browser,
            success=True,
            totp_secret="S",
            access_token="old-at",
            auth_body={"accessToken": "old-at"},
            warning="",
            email="a@example.com",
            mailbox=object(),
            password=None,
            password_used=False,
            device_id="d",
            proxy=None,
            chat_base="https://chatgpt.com",
            config={},
            timeout=60,
        )
    assert at == "old-at" and ch == "" and "twofa_post_token_refresh_failed" in warn
