"""Offline tests for the in-browser post-2FA relogin and token refresh."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

from sms_tool.registration_drivers.base import BrowserRegistrationError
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


def test_browser_relogin_waits_for_signup_ready_before_filling_email():
    kw = _relogin_kwargs()
    order: list[str] = []
    with (
        patch.object(orchestrator, "_goto_with_retry", side_effect=lambda *a, **k: order.append("goto")),
        patch.object(orchestrator.form_steps, "_maybe_accept_cookies"),
        patch.object(orchestrator.page_state, "_manual_challenge", return_value=False),
        patch.object(
            orchestrator,
            "_ensure_signup_ready_with_reload",
            side_effect=lambda *a, **k: order.append("signup_ready"),
        ) as ready,
        patch.object(orchestrator.form_steps, "_fill_email", side_effect=lambda *a, **k: order.append("fill_email")),
        patch.object(orchestrator.page_state, "_wait_for_registration_state", return_value="otp"),
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", return_value=None),
    ):
        out = orchestrator._refresh_post_totp_in_browser(**kw)

    ready.assert_called_once()
    assert order.index("signup_ready") < order.index("fill_email")
    assert out["ok"] is False and out["error"].startswith("twofa_refresh_")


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


def test_post_totp_otp_resends_and_recovers_after_first_round_timeout():
    kw = _relogin_kwargs()
    # Round 0 poll -> None (triggers resend), resend + round 1 poll -> code.
    with (
        patch.object(orchestrator, "_goto_with_retry"),
        patch.object(orchestrator.form_steps, "_maybe_accept_cookies"),
        patch.object(orchestrator.form_steps, "_fill_email"),
        patch.object(orchestrator.page_state, "_manual_challenge", return_value=False),
        patch.object(orchestrator.page_state, "_wait_for_registration_state", return_value="otp"),
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", side_effect=[None, "654321"]) as poll,
        patch.object(orchestrator, "_try_restart_or_resend_otp", return_value=(kw["page"], True)) as resend,
        patch.object(orchestrator.form_steps, "_fill_otp"),
        patch.object(orchestrator, "_is_totp_challenge", return_value=False),
        patch.object(orchestrator, "_wait_for_relogin_landing", return_value="authenticated"),
        patch.object(orchestrator.decisions, "needs_chat_base_navigation", return_value=False),
        patch.object(
            orchestrator.session,
            "_session_payload_in_page",
            return_value={"body": {"accessToken": "fresh-at"}, "access_token": "fresh-at"},
        ),
        patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 200}),
        patch.object(orchestrator, "_safe_browser_cookie_header", return_value="c"),
        patch.object(orchestrator.mailbox_pkg, "snapshot_mailbox_message"),
    ):
        out = orchestrator._refresh_post_totp_in_browser(**kw)
    assert out["ok"] is True and out["access_token"] == "fresh-at"
    resend.assert_called_once()
    assert poll.call_count == 2


def test_post_totp_otp_timeout_falls_back_with_warning_and_emits_operator_notice():
    browser = MagicMock()
    browser.cookie_header.return_value = "old-cookie"
    with (
        patch.object(
            orchestrator,
            "_refresh_post_totp_in_browser",
            return_value={"ok": False, "error": "twofa_refresh_otp_timeout"},
        ),
        patch.object(orchestrator, "_safe_browser_cookie_header", return_value=""),
        patch("sms_tool.observability.operator_output.emit") as emit_op,
    ):
        at, _body, _ch, warn = orchestrator._apply_post_totp_token_refresh(
            browser=browser,
            success=True,
            totp_secret="S",
            access_token="old-at",
            auth_body={},
            warning="",
            email="a@example.com",
            mailbox=object(),
            mailbox_service=MagicMock(),
            password=None,
            password_used=False,
            device_id="d",
            proxy=None,
            chat_base="https://chatgpt.com",
            auth_base="https://auth.openai.com",
            start_url="https://chatgpt.com/auth/login",
            config={},
            timeout=60,
        )
    assert at == "old-at" and "twofa_post_token_refresh_failed" in warn
    emit_op.assert_called_once()


def test_signup_ready_reload_uses_early_default_and_bounded_reload_timeout():
    page = MagicMock()
    with (
        patch.object(
            orchestrator.page_state,
            "_ensure_signup_page_ready",
            side_effect=[BrowserRegistrationError("browser_email_field_missing"), None],
        ) as ready,
    ):
        orchestrator._ensure_signup_ready_with_reload(page, timeout=90, config={"registration": {}})
    assert ready.call_args_list[0].kwargs["timeout_seconds"] == 22
    assert ready.call_args_list[1].kwargs["timeout_seconds"] == 25
    assert page.reload.call_args.kwargs["timeout"] == 20_000


def _make_jwt(iat: float) -> str:
    import base64
    import json

    def seg(obj: dict) -> str:
        raw = json.dumps(obj).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    return f"{seg({'alg': 'none', 'typ': 'JWT'})}.{seg({'iat': iat, 'sub': 'u1'})}.sig"


def test_relogin_landing_single_evaluate_and_cookie_session_proof():
    page = MagicMock()
    page.evaluate.return_value = {
        "url": "https://chatgpt.com/",
        "host": "chatgpt.com",
        "path": "/",
        "otp": False,
        "totp": False,
        "challenge": False,
        "invalid": False,
    }
    browser = MagicMock()
    browser.context.cookies.return_value = [{"name": "__Secure-next-auth.session-token", "value": "tok"}]
    with (
        patch.object(orchestrator.time, "sleep", return_value=None),
        patch.object(orchestrator.page_state, "_quick_auth_state", side_effect=AssertionError("no extra DOM probes")),
        patch.object(orchestrator, "_is_totp_challenge", side_effect=AssertionError("no extra DOM probes")),
    ):
        out = orchestrator._wait_for_relogin_landing(
            page, browser, timeout_seconds=5, want_totp=True, config={}, grace_seconds=0
        )
    assert out == "authenticated"
    assert page.evaluate.call_count == 1


def test_relogin_landing_timeout_grace_recovers_boundary_redirect():
    clock = {"t": 0.0}

    def _sleep(sec: float) -> None:
        clock["t"] += sec

    def _evaluate(script: str, *args: Any) -> dict[str, Any]:
        if clock["t"] < 1.0:
            return {"url": "https://chatgpt.com/auth/callback?code=x", "host": "chatgpt.com", "path": "/auth/callback"}
        return {"url": "https://chatgpt.com/", "host": "chatgpt.com", "path": "/"}

    page = MagicMock()
    page.evaluate.side_effect = _evaluate
    browser = MagicMock()
    browser.context.cookies.return_value = [{"name": "__Secure-next-auth.session-token"}]
    with (
        patch.object(orchestrator.time, "monotonic", side_effect=lambda: clock["t"]),
        patch.object(orchestrator.time, "sleep", side_effect=_sleep),
    ):
        out = orchestrator._wait_for_relogin_landing(
            page, browser, timeout_seconds=1, want_totp=True, config={}, grace_seconds=15.0
        )
    assert out == "authenticated"
    assert clock["t"] < 4.0  # recovered early inside grace instead of waiting full 15s


def test_relogin_landing_chat_url_without_session_proof_is_not_authenticated():
    page = MagicMock()
    page.evaluate.return_value = {"url": "https://chatgpt.com/", "host": "chatgpt.com", "path": "/"}
    browser = MagicMock()
    browser.context.cookies.return_value = []
    clock = {"t": 0.0}
    with (
        patch.object(orchestrator.time, "monotonic", side_effect=lambda: clock["t"]),
        patch.object(orchestrator.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)),
        patch.object(orchestrator.session, "_fetch_session_in_page", return_value={"status": 401, "body": {}}),
    ):
        out = orchestrator._wait_for_relogin_landing(
            page, browser, timeout_seconds=1, want_totp=False, config={}, grace_seconds=0.5
        )
    assert out == "unknown"


def test_poll_session_min_token_iat_skips_cached_old_at():
    import time as _time

    now = _time.time()
    old_at = _make_jwt(now - 120)
    fresh_at = _make_jwt(now + 5)
    bodies = [
        {"status": 200, "body": {"accessToken": old_at, "user": {"email": "a@example.com"}}},
        {"status": 200, "body": {"accessToken": fresh_at, "user": {"email": "a@example.com"}}},
    ]
    clock = {"t": 0.0}
    with (
        patch.object(
            session_mod, "_fetch_session_in_page", side_effect=lambda _pg, _url, _ms: bodies.pop(0)
        ) as fetch_mock,
        patch.object(session_mod.time, "monotonic", side_effect=lambda: clock["t"]),
        patch.object(session_mod.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)),
    ):
        out = session_mod._session_payload_in_page(
            MagicMock(), "https://chatgpt.com", "a@example.com", timeout_seconds=5, min_token_iat=now - 10
        )
    assert out["access_token"] == fresh_at
    assert fetch_mock.call_count == 2


def test_post_totp_mint_reloads_when_first_pull_returns_pre_landing_iat():
    import time as _time

    now = _time.time()
    old_at = _make_jwt(now - 120)
    fresh_at = _make_jwt(now + 10)
    page = MagicMock()
    page.url = "https://chatgpt.com/"
    browser = MagicMock()
    browser.page = page
    with (
        patch.object(
            orchestrator.session,
            "_session_payload_in_page",
            side_effect=[
                {"access_token": old_at, "body": {}},
                {"access_token": fresh_at, "body": {"accessToken": fresh_at}},
            ],
        ) as pull,
        patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 200}),
        patch.object(orchestrator, "_safe_browser_cookie_header", return_value="new-c"),
        patch.object(orchestrator.decisions, "needs_chat_base_navigation", return_value=False),
    ):
        out = orchestrator._mint_fresh_post_totp_session_token(
            page,
            browser,
            chat_base="https://chatgpt.com",
            email="a@example.com",
            driver_name="browser302",
            timeout=60,
            previous_access_token="pre-2fa-at",
        )
    assert out["ok"] is True and out["access_token"] == fresh_at
    assert pull.call_count == 2
    assert pull.call_args_list[0].kwargs["min_token_iat"] >= now - 30
    page.reload.assert_called_once()


def test_post_totp_mint_never_falls_back_to_previous_pre_2fa_at():
    page = MagicMock()
    page.url = "https://chatgpt.com/"
    with (
        patch.object(
            orchestrator.session,
            "_session_payload_in_page",
            return_value={"access_token": "old-pre-2fa-at", "body": {}},
        ),
        patch.object(orchestrator.decisions, "needs_chat_base_navigation", return_value=False),
    ):
        out = orchestrator._mint_fresh_post_totp_session_token(
            page,
            MagicMock(),
            chat_base="https://chatgpt.com",
            email="a@example.com",
            driver_name="browser302",
            timeout=60,
            previous_access_token="old-pre-2fa-at",
        )
    assert out["ok"] is False and out["error"] == "twofa_refresh_stale_token"


def test_final_browser_at_gate_marks_401_at_as_at_invalid_in_db_and_session():
    from sms_tool.session.builder import build_session_file
    from sms_tool.store.normalize import _status

    with patch.object(
        orchestrator,
        "_probe_browser_registration_token",
        return_value=(False, "unauthorized", "", {"status_code": 401}),
    ):
        final_probe, warn, pending, overrides = orchestrator._final_browser_at_gate(
            MagicMock(),
            "dead-pre-2fa-at",
            {},
            proxy=None,
            config={},
            probe_fn=None,
            timeout=30,
            pre_refresh_at="dead-pre-2fa-at",
            totp_secret="TOTPSECRET",
            success=True,
            warning="twofa_post_token_refresh_failed",
            probe={"status_code": 200},  # stale pre-2FA probe must NOT survive
            at_probe_pending=False,
        )
    assert final_probe["status_code"] == 401 and pending is False
    assert overrides["status"] == "at_invalid" and overrides["post_registration_ready"] is False
    assert "at_invalid_relogin_required" in warn and "at_invalid_relogin_required" in overrides["registration_warning"]

    result = {
        "success": True,
        "email": "a@example.com",
        "access_token": "dead-pre-2fa-at",
        "cookie_header": "cookie=1",
        "mailbox": {},
        **overrides,
    }
    session_file = build_session_file(result)
    assert session_file["status"] == "at_invalid" and session_file["success"] is True
    assert session_file["access_token"]  # row still persists so cookies/TOTP aren't lost
    assert _status(session_file, {}, session_file["access_token"]) == "at_invalid"


def test_try_restart_or_resend_otp_clicks_localized_verification_resend():
    page = MagicMock()
    page.evaluate.return_value = True
    with (
        patch.object(orchestrator.dom_fields, "_page_is_alive", return_value=True),
        patch.object(orchestrator.dom_fields, "_click_resend", return_value=False),
    ):
        out, resent = orchestrator._try_restart_or_resend_otp(
            MagicMock(),
            page,
            start_url="https://chatgpt.com/auth/login",
            email="a@example.com",
            password="",
            timeout=30,
            config={},
        )
    assert out is page and resent is True
    assert "resend" in page.evaluate.call_args.args[0].lower()


def test_post_totp_otp_poll_relaxes_timestamp_after_resend():
    calls: list[dict] = []

    def fake_poll(_mailbox_service, _mailbox, **kw):
        calls.append(kw)
        return "123456" if len(calls) == 3 else None

    with (
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", side_effect=fake_poll),
        patch.object(orchestrator, "_try_restart_or_resend_otp", return_value=(MagicMock(), True)),
    ):
        page, code = orchestrator._poll_post_totp_login_otp(
            MagicMock(),
            browser=MagicMock(),
            mailbox_service=MagicMock(),
            mailbox=MagicMock(),
            driver_name="browser302",
            start_url="https://chatgpt.com/auth/login",
            email="a@example.com",
            password="",
            timeout=60,
            otp_timeout=30,
            otp_issued_after=1798249000,
            proxy=None,
            config={},
        )
    assert code == "123456" and page is not None
    assert calls[0]["issued_after_unix"] == 1798249000
    assert calls[2]["issued_after_unix"] >= 1798249000 - 30


def test_final_browser_at_gate_warns_on_transport_unknown():
    with patch.object(
        orchestrator,
        "_probe_browser_registration_token",
        return_value=(False, "transport", "", {"status_code": 0}),
    ):
        final_probe, warn, pending, overrides = orchestrator._final_browser_at_gate(
            MagicMock(),
            "pre-2fa-at",
            {},
            proxy=None,
            config={},
            probe_fn=None,
            timeout=30,
            pre_refresh_at="pre-2fa-at",
            totp_secret="TOTPSECRET",
            success=True,
            warning="twofa_post_token_refresh_failed",
            probe={"status_code": 200},
            at_probe_pending=False,
        )
    assert final_probe["status_code"] == 0 and pending is True
    assert "at_probe_transport_unknown" in warn
    assert overrides == {}


def test_post_totp_relogin_emits_split_stage_labels():
    stages: list[str] = []
    kw = _relogin_kwargs()
    page = kw["page"]
    browser = kw["browser"]
    with (
        patch.object(
            orchestrator.registration_progress, "registration_stage", side_effect=lambda s, **k: stages.append(s)
        ),
        patch.object(orchestrator, "_goto_with_retry"),
        patch.object(orchestrator.form_steps, "_maybe_accept_cookies"),
        patch.object(orchestrator.form_steps, "_fill_email"),
        patch.object(orchestrator.page_state, "_manual_challenge", return_value=False),
        patch.object(orchestrator.page_state, "_wait_for_registration_state", side_effect=["otp"]),
        patch.object(orchestrator.flow_steps, "_poll_browser_otp", return_value="123456"),
        patch.object(orchestrator.form_steps, "_fill_otp"),
        patch.object(orchestrator, "_is_totp_challenge", return_value=False),
        patch.object(orchestrator, "_wait_for_relogin_landing", return_value="authenticated"),
        patch.object(orchestrator.decisions, "needs_chat_base_navigation", return_value=False),
        patch.object(orchestrator.mailbox_pkg, "snapshot_mailbox_message"),
        patch.object(
            orchestrator.session, "_session_payload_in_page", return_value={"access_token": "fresh-at", "body": {}}
        ),
        patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 200}),
        patch.object(orchestrator, "_safe_browser_cookie_header", return_value="ck"),
    ):
        out = orchestrator._refresh_post_totp_in_browser(**kw)
    assert out["ok"] is True
    relogin_stages = [s for s in stages if s.startswith("twofa_relogin_")]
    assert relogin_stages[:3] == ["twofa_relogin_nav", "twofa_relogin_email_fill", "twofa_relogin_email_wait"]
    assert "twofa_relogin_start" not in relogin_stages


def test_pre_totp_token_keeps_at1_only_when_probe_200_and_policy_allows():
    browser = MagicMock()
    with patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 200}) as probe:
        assert orchestrator._pre_totp_token_still_active(browser, "a@example.com", "at1", 90, {}) is True
        assert probe.call_args.kwargs["retries"] == 0
    with patch.object(orchestrator.session, "_browser_access_token_probe", return_value={"status_code": 401}):
        assert orchestrator._pre_totp_token_still_active(browser, "a@example.com", "at1", 90, {}) is False
    with patch.object(orchestrator.session, "_browser_access_token_probe") as probe:
        cfg = {"registration": {"browser_post_2fa_relogin": "always"}}
        assert orchestrator._pre_totp_token_still_active(browser, "a@example.com", "at1", 90, cfg) is False
        probe.assert_not_called()
    never = {"registration": {"browser_post_2fa_relogin": "never"}}
    assert orchestrator._pre_totp_token_still_active(browser, "a@example.com", "at1", 90, never) is True
    assert orchestrator._pre_totp_token_still_active(browser, "a@example.com", "", 90, never) is False


def test_clear_auth_session_cookies_preserves_cloudflare_and_device_trust():
    class Ctx:
        def __init__(self):
            self.cleared = False
            self.added: list[dict[str, Any]] = []

        def cookies(self):
            return [
                {"name": "cf_clearance", "value": "c", "domain": ".chatgpt.com", "path": "/"},
                {"name": "oai-did", "value": "d", "domain": ".openai.com", "path": "/"},
                {"name": "__Secure-next-auth.session-token", "value": "s", "domain": ".chatgpt.com"},
            ]

        def clear_cookies(self):
            self.cleared = True

        def add_cookies(self, items):
            self.added.extend(items)

    ctx = Ctx()
    orchestrator._clear_auth_session_cookies_preserving_trust(SimpleNamespace(context=ctx))
    assert ctx.cleared is True
    assert {c["name"] for c in ctx.added} == {"cf_clearance", "oai-did"}


def test_browser302_identity_context_pins_chrome152_for_liveness_probes():
    identity, _ = orchestrator._build_browser_identity_context(
        proxy=None,
        proxy_metadata=None,
        device_id="dev",
        account_key="k",
        browser_identity={"driver": "browser302"},
        browser_profile={},
        browser_geo=None,
        browser_geo_enabled=False,
        config={},
    )
    assert identity["fingerprint_key"] == "chrome152"


def test_enroll_and_refresh_skips_cold_relogin_when_at1_still_active():
    browser = MagicMock()
    browser.cookie_header.return_value = "ck"
    page = MagicMock()
    with (
        patch.object(orchestrator, "_enroll_browser_totp_and_warmup", return_value=({"ok": True}, "SECRET")),
        patch.object(orchestrator, "_pre_totp_token_still_active", return_value=True),
        patch.object(orchestrator, "_apply_post_totp_token_refresh") as apply,
        patch.object(orchestrator.chatgpt_bootstrap, "run_authenticated_bootstrap") as boot,
        patch.object(orchestrator.session, "_post_registration_dwell") as dwell,
    ):
        out = orchestrator._enroll_and_refresh_post_totp(
            page=page,
            browser=browser,
            machine=MagicMock(),
            driver_name="browser302",
            email="a@example.com",
            mailbox=MagicMock(),
            mailbox_service=MagicMock(),
            password=None,
            password_used=False,
            device_id="dev",
            proxy=None,
            chat_base="https://chatgpt.com",
            auth_base="https://auth.openai.com",
            start_url="https://chatgpt.com/auth/login",
            timeout=90,
            otp_timeout=90,
            config={},
            enroll_2fa=True,
            success=True,
            access_token="at1",
            auth_body={"x": 1},
            warning="",
        )
    assert out[0] == "at1" and out[2] == "ck" and out[3] == ""
    assert out[4]["ok"] is True and out[5] == "SECRET"
    apply.assert_not_called()
    boot.assert_called_once()
    dwell.assert_called_once_with({})
