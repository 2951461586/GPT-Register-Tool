"""Regression tests for 2026-11-30 protocol registration fixes & optimizations.

Covers:
1. Cookieless ``auth_session_pending`` recovery (callback replay + email-OTP fallback).
2. Curated-market ``verify_hint=True`` skips slow JSON timezone probes.
3. Fast-fail TCP/CONNECT tuple timeout in ``http_client`` and ``WreqSession``.
4. Non-blocking ``AsyncPromotionQueue`` background promotion decoupling.
"""

from __future__ import annotations

from http.cookiejar import Cookie, CookieJar
import threading
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import Mock, patch

from sms_tool.commands import registration as reg_cmd
from sms_tool.geo.resolver import ProxyGeo
from sms_tool.registration import account_stages, checkpoint
from sms_tool.registration.runtime import RegistrationRuntimeState
from sms_tool.transport import fingerprint_pool, http_client

if TYPE_CHECKING:
    from sms_tool.commands.registration import RegistrationCommandContext
    from sms_tool.registration.state import RegistrationWorkflow


def _make_cookie(name: str, value: str, domain: str = "chatgpt.com") -> Cookie:
    return Cookie(
        version=0,
        name=name,
        value=value,
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=True,
        domain_initial_dot=False,
        path="/",
        path_specified=True,
        secure=True,
        expires=None,
        discard=True,
        comment=None,
        comment_url=None,
        rest={},
    )


def test_checkpoint_records_nextauth_presence_and_continue_url():
    jar = CookieJar()
    jar.set_cookie(_make_cookie("__Secure-next-auth.session-token", "sess-tok"))
    state = RegistrationRuntimeState(
        username="user@example.test",
        create_ok=True,
        create_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=abc"},
        session=SimpleNamespace(cookies=SimpleNamespace(jar=jar)),
    )
    payload = checkpoint.build_checkpoint_payload(state, lambda: {})
    assert payload["has_nextauth_session"] is True
    assert payload["create_account_continue_url"] == "https://chatgpt.com/api/auth/callback/openai?code=abc"

    restored = RegistrationRuntimeState()
    checkpoint.apply_resume_payload(restored, payload)
    assert restored.create_data["continue_url"] == "https://chatgpt.com/api/auth/callback/openai?code=abc"


def test_fetch_auth_session_replays_callback_when_nextauth_cookie_missing():
    jar = CookieJar()
    session = SimpleNamespace(cookies=SimpleNamespace(jar=jar))
    state = RegistrationRuntimeState(
        username="user@example.test",
        create_ok=True,
        existing_account=False,
        auth_base="https://auth.openai.com",
        chat_base="https://chatgpt.com",
        create_data={"continue_url": "https://chatgpt.com/api/auth/callback/openai?code=xyz"},
        session=session,
    )

    def follow_continue(sess, url, headers, **kwargs):
        sess.cookies.jar.set_cookie(_make_cookie("__Secure-next-auth.session-token", "recovered-cookie"))

    fetch_calls = {"n": 0}

    def fake_fetch(_sess, _base, _headers):
        fetch_calls["n"] += 1
        if fetch_calls["n"] == 1:
            return {"status_code": 200, "body": {}}
        return {"status_code": 200, "body": {"accessToken": "recovered-at"}}

    ops = SimpleNamespace(
        _fetch_auth_session=fake_fetch,
        _auth_session_access_token=lambda body: str((body or {}).get("accessToken") or ""),
        _create_account_continue_url=lambda data: str((data or {}).get("continue_url") or ""),
        _follow_continue_url=Mock(side_effect=follow_continue),
    )
    wf = SimpleNamespace(
        r=ops,
        runtime=state,
        config={},
        _persist_checkpoint=Mock(),
        _install_edge_challenge_hook=Mock(),
    )

    account_stages.fetch_auth_session(cast("RegistrationWorkflow", wf))
    assert state.access_token == "recovered-at"
    assert ops._follow_continue_url.call_count == 1
    wf._persist_checkpoint.assert_called_with("at_probe_pending")


def test_fetch_auth_session_falls_back_to_email_otp_relogin_when_still_cookieless(monkeypatch):
    jar = CookieJar()
    session = SimpleNamespace(cookies=SimpleNamespace(jar=jar))
    login_session = SimpleNamespace(cookies=SimpleNamespace(jar=CookieJar()))
    monkeypatch.setattr(account_stages, "_new_registration_session", lambda proxy="": login_session)

    state = RegistrationRuntimeState(
        username="user@example.test",
        device_id="did-1",
        session_logging_id="slid-1",
        create_ok=True,
        existing_account=False,
        auth_base="https://auth.openai.com",
        chat_base="https://chatgpt.com",
        mailbox=SimpleNamespace(email="user@example.test"),
        session=session,
    )

    def fake_fetch(sess, _base, _headers):
        if sess is login_session:
            return {"status_code": 200, "body": {"accessToken": "otp-recovered-at"}}
        return {"status_code": 200, "body": {}}

    ops = SimpleNamespace(
        _fetch_auth_session=fake_fetch,
        _auth_session_access_token=lambda body: str((body or {}).get("accessToken") or ""),
        _create_account_continue_url=lambda _data: "",
        _follow_continue_url=Mock(),
        _set_oai_did_cookie=Mock(),
        _stored_registration_totp=lambda _email: "",
        _login_existing_account_with_email_otp=Mock(return_value={"ok": True}),
    )
    wf = SimpleNamespace(
        r=ops,
        runtime=state,
        config={},
        _persist_checkpoint=Mock(),
        _install_edge_challenge_hook=Mock(),
    )

    account_stages.fetch_auth_session(cast("RegistrationWorkflow", wf))
    assert state.access_token == "otp-recovered-at"
    assert state.session is login_session
    assert ops._login_existing_account_with_email_otp.call_args.kwargs["allow_passwordless"] is True


def test_fingerprint_pool_curated_verify_hint_avoids_timezone_json_probe():
    seen_calls: list[tuple[str, bool, bool]] = []

    class FakeResolver:
        def resolve(self, proxy, *, hint="", need_timezone=False, verify_hint=None):
            seen_calls.append((hint, bool(need_timezone), bool(verify_hint)))
            return ProxyGeo(country="JP", source="probe")

    pool = fingerprint_pool.FingerprintPool(mode="round_robin", verify_hint=True, measure_asn=False)
    with patch("sms_tool.geo.shared_geo_resolver", return_value=FakeResolver()):
        profile = pool.next("http://user_region-jp:pass@proxy.example:8080")

    assert profile.country == "JP"
    assert profile.timezone == "Asia/Tokyo"
    assert seen_calls == [("JP", False, True)]


def test_http_client_expands_scalar_timeout_to_fast_fail_connect_tuple():
    seen = []

    class FakeSession:
        def get(self, _url, **kwargs):
            seen.append(kwargs["timeout"])
            return SimpleNamespace(status_code=200, headers={})

    with patch.object(http_client, "CFG", {"timeouts": {"connect": 7, "request": 20}}):
        http_client.request_with_retry(FakeSession(), "get", "https://example.test", attempts=1, timeout=20)
    assert seen == [(7.0, 20.0)]


def test_async_promotion_queue_runs_non_blocking_and_populates_markers():
    started = threading.Event()
    release = threading.Event()

    def slow_probe(emails, **_kwargs):
        started.set()
        release.wait(timeout=3.0)
        return {
            "ok": True,
            "total": len(emails),
            "success": len(emails),
            "failed": 0,
            "unauthorized": 0,
            "transport_failed": 0,
            "persist_failed": 0,
            "trial_eligible": 1,
            "team_trial_eligible": 0,
            "results": [{"email": emails[0], "ok": True}],
        }

    args = SimpleNamespace(check_promotion_after_registration=True, refresh_timeout=20)
    ctx = SimpleNamespace(check_registered_promotions=slow_probe)
    marker: dict = {}

    with reg_cmd.AsyncPromotionQueue(args, cast("RegistrationCommandContext", ctx), max_workers=2) as queue:
        t0 = time.monotonic()
        assert queue.submit("a@example.test", marker) is True
        elapsed = time.monotonic() - t0
        assert elapsed < 0.5
        assert started.wait(timeout=2.0)
        release.set()

    assert marker["promotion_report"]["total"] == 1
    assert marker["promotion_report"]["trial_eligible"] == 1
