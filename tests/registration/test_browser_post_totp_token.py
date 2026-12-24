"""Offline tests for post-2FA OAuth token refresh after TOTP activation."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock, patch

from sms_tool.registration_drivers.browser_flow import orchestrator, session as session_mod


def _kw(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = dict(
        email="a@example.com",
        mailbox={"email": "a@example.com", "provider": "remail", "token": "mb-token"},
        totp_secret="BASE32SECRET",
        password="",
        previous_access_token="old-at",
        device_id="dev-1",
        proxy="http://proxy.example:8080",
        timeout_seconds=120,
    )
    base.update(overrides)
    return base


def test_refresh_post_totp_session_replaces_revoked_token():
    relogin_result = {
        "ok": True,
        "_verified_data": {
            "access_token": "new-at",
            "auth_session": {"accessToken": "new-at"},
            "cookie_header": "__Secure-next-auth.session-token=new",
        },
    }
    with patch("sms_tool.accounts.account_recovery.relogin_chatgpt_email_account", return_value=relogin_result) as m:
        out = session_mod._refresh_post_totp_session(**_kw())

    assert out["ok"] is True
    assert out["access_token"] == "new-at"
    assert "new" in out["cookie_header"]
    payload = m.call_args.args[0]
    assert payload["totp_secret"] == "BASE32SECRET"
    assert payload["mailbox"]["token"] == "mb-token"
    assert m.call_args.kwargs["persist"] is False


def test_refresh_post_totp_session_rejects_echoed_old_token():
    relogin_result = {
        "ok": True,
        "_verified_data": {"access_token": "old-at", "auth_session": {"accessToken": "old-at"}},
    }
    with patch("sms_tool.accounts.account_recovery.relogin_chatgpt_email_account", return_value=relogin_result):
        out = session_mod._refresh_post_totp_session(**_kw())

    assert out["ok"] is False
    assert out["error"] == "twofa_refresh_stale_token"


def test_refresh_post_totp_session_propagates_deactivated_error():
    with patch(
        "sms_tool.accounts.account_recovery.relogin_chatgpt_email_account",
        return_value={"ok": False, "error": "existing_login_totp_verify_failed:403:account_deactivated"},
    ):
        out = session_mod._refresh_post_totp_session(**_kw())
    assert out["ok"] is False and "account_deactivated" in out["error"]


def test_apply_post_totp_token_refresh_updates_only_when_verified():
    browser = MagicMock()
    browser.cookie_header.return_value = "old-cookie"
    kw: dict[str, Any] = dict(
        browser=browser,
        success=True,
        totp_secret="S",
        access_token="old-at",
        auth_body={"accessToken": "old-at"},
        warning="",
        email="a@example.com",
        mailbox=object(),
        password="pw",
        password_used=True,
        device_id="dev-1",
        proxy=None,
        chat_base="https://chatgpt.com",
        config={"chatgpt": {"auth_base_url": "https://auth.openai.com"}},
        timeout=60,
    )
    with patch.object(
        orchestrator.session,
        "_refresh_post_totp_session",
        return_value={
            "ok": True,
            "access_token": "new-at",
            "body": {"accessToken": "new-at"},
            "cookie_header": "new-c",
        },
    ):
        at, body, ch, warn = orchestrator._apply_post_totp_token_refresh(**kw)
    assert (at, body["accessToken"], ch, warn) == ("new-at", "new-at", "new-c", "")

    with patch.object(orchestrator.session, "_refresh_post_totp_session", return_value={"ok": False, "error": "x"}):
        at, body, ch, warn = orchestrator._apply_post_totp_token_refresh(**kw)
    assert at == "old-at" and ch == "old-cookie" and "twofa_post_token_refresh_failed" in warn
