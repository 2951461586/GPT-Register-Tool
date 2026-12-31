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
from typing import TYPE_CHECKING, Any, cast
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


def test_ipoasis_sess_strip_and_rotate_match_python_and_rust(monkeypatch):
    from sms_tool.phone.phone_proxy import refresh_proxy_sid
    from sms_tool.proxy import entry as proxy_entry

    sample = "http://user-demo_9061-region-us-sess-755229-sessTime-10:secret@gate-us.ipoasis.com:8668"
    expected_stripped = "http://user-demo_9061-region-us-sess-SESSION-sessTime-10:secret@gate-us.ipoasis.com:8668"

    rust_stripped = proxy_entry.strip_session_id(sample)
    assert rust_stripped == expected_stripped
    monkeypatch.setattr(proxy_entry, "_NATIVE_PROXY_ENTRY", None)
    assert proxy_entry.strip_session_id(sample) == expected_stripped

    refreshed = refresh_proxy_sid(sample)
    assert refreshed != sample
    assert "-region-us-sess-" in refreshed
    assert "-sessTime-10:" in refreshed
    assert proxy_entry.strip_session_id(refreshed) == expected_stripped


def test_access_token_probe_rotates_ipoasis_session_on_transport_retry():
    from sms_tool.registration import outcome

    seen_proxies: list[str] = []

    def fake_probe(_account, *, proxy=None, timeout=30):
        seen_proxies.append(str(proxy or ""))
        if len(seen_proxies) == 1:
            return {"status_code": 0, "error": "curl: (56) Proxy CONNECT aborted"}
        return {"status_code": 200}

    sample = "http://user-demo_9061-region-us-sess-755229-sessTime-10:secret@gate-us.ipoasis.com:8668"
    res = outcome._probe_registration_access_token(
        "at-1",
        {},
        proxy=sample,
        cfg={"registration": {"at_stability_probe_count": 1}},
        probe_fn=fake_probe,
        stage_fn=lambda _s: None,
        sleep_fn=lambda _s: None,
    )
    assert res["status_code"] == 200
    assert len(seen_proxies) == 2
    assert seen_proxies[0] == sample
    assert seen_proxies[1] != sample
    assert "-region-us-sess-" in seen_proxies[1]


def test_preflight_cache_reuses_recent_success_and_evicts_on_failure():
    from sms_tool.registration import preflight as rp

    rp.clear_preflight_cache()
    calls = {"n": 0}

    class FakeSession:
        def __init__(self):
            self.proxies = {}

        def close(self):
            pass

    def fake_req(_session, _method, _url, **_kwargs):
        calls["n"] += 1
        return SimpleNamespace(status_code=200, text="", headers={})

    with (
        patch.object(rp, "_transport_session", lambda: FakeSession()),
        patch.object(rp, "request_with_retry", side_effect=fake_req),
        patch.object(
            rp,
            "auth_fingerprint_capabilities",
            return_value={"configured": ["chrome146"], "available": ["chrome146"], "missing": []},
        ),
        patch.object(rp, "_sentinel_frame_version", return_value="sv-test"),
        patch.object(rp, "auth_impersonate", return_value="chrome146"),
        patch.object(rp, "current_auth_fingerprint", return_value={"impersonate": "chrome146"}),
    ):
        r1 = rp.registration_network_preflight("http://cache.proxy.test:8080", proxy_attempts=1, use_cache=True)
        r2 = rp.registration_network_preflight("http://cache.proxy.test:8080", proxy_attempts=1, use_cache=True)
        assert r1["ok"] is True and r2["ok"] is True
        assert calls["n"] == 3  # second call hit cache

        rp.invalidate_preflight_cache("http://cache.proxy.test:8080")
        rp.registration_network_preflight("http://cache.proxy.test:8080", proxy_attempts=1, use_cache=True)
        assert calls["n"] == 6
    rp.clear_preflight_cache()


def test_remail_default_otp_timeout_and_resend_share_single_owner():
    import json
    from pathlib import Path

    from sms_tool.auth_flow import otp as auth_flow_otp
    from sms_tool.mailbox import router as mailbox_router
    from sms_tool.registration import otp_stages, otp_strategy
    from sms_tool.registration.handlers import RegistrationEmailWorkflow

    wf = RegistrationEmailWorkflow.__new__(RegistrationEmailWorkflow)
    wf.config = {}
    wf.runtime = RegistrationRuntimeState(
        email_cfg={},
        mailbox=SimpleNamespace(provider="remail"),
    )
    assert mailbox_router.DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS == 38
    assert otp_strategy.DEFAULT_REMAIL_OTP_RESEND_AFTER_SECONDS == 20
    assert wf._otp_poll_timeout() == mailbox_router.DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS
    assert auth_flow_otp._default_otp_timeout(wf.runtime.mailbox) == mailbox_router.DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS
    assert (
        mailbox_router.default_otp_timeout_for_provider("remail") == mailbox_router.DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS
    )

    wf.runtime.mailbox = SimpleNamespace(provider="icloud_url")
    assert wf._otp_poll_timeout() == mailbox_router.DEFAULT_ICLOUD_OTP_TIMEOUT_SECONDS
    assert auth_flow_otp._default_otp_timeout(wf.runtime.mailbox) == mailbox_router.DEFAULT_ICLOUD_OTP_TIMEOUT_SECONDS

    wf.runtime.mailbox = SimpleNamespace(provider="remail")
    wf.runtime.otp.email_cfg = {"otp_timeout": 240}
    assert wf._otp_poll_timeout() == 240

    # Pin config.example.json against the single Python owner so they never drift.
    example_cfg = json.loads((Path(__file__).resolve().parents[2] / "config.example.json").read_text(encoding="utf-8"))
    assert example_cfg["email_registration"]["remail_otp_resend_after_seconds"] == (
        otp_strategy.DEFAULT_REMAIL_OTP_RESEND_AFTER_SECONDS
    )

    # Verify wait_email_otp passes the unified 20s default rather than a drifted 30s copy.
    seen_resend_after: list[object] = []

    def fake_poll(_mailbox, **kwargs):
        seen_resend_after.append(kwargs.get("resend_after_seconds"))
        return "123456"

    stage_wf: Any = SimpleNamespace(
        config={"email_registration": {}},
        runtime=RegistrationRuntimeState(
            mailbox=SimpleNamespace(provider="remail", email="demo@example.invalid"),
            otp_send_dump={"client_auth_session_keys": ["email_verification_mode"], "signals": {}},
            mailbox_service=SimpleNamespace(poll_otp=Mock()),
        ),
        r=SimpleNamespace(otp_poll=SimpleNamespace(poll=fake_poll, subject_keywords="code", resend=Mock())),
        _otp_poll_timeout=lambda: mailbox_router.DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS,
        _abort=Mock(),
        _otp_timeout_error=lambda: "email_otp_poll_timeout:mailbox_side_no_code",
    )
    otp_stages.wait_email_otp(stage_wf)
    assert seen_resend_after == [otp_strategy.DEFAULT_REMAIL_OTP_RESEND_AFTER_SECONDS]


def test_post_registration_skips_duplicate_deep_liveness_when_at_probe_200(tmp_path):
    from sms_tool.config import current_config_data

    cfg = {
        **dict(current_config_data()),
        "storage": {"sqlite_path": str(tmp_path / "a.sqlite3")},
        "account_health": {"post_registration_enabled": True},
    }
    args = SimpleNamespace(
        registration_batch_id="dedup-test",
        check_promotion_after_registration=False,
        import_cpa=False,
        workers=1,
        proxy=None,
        refresh_timeout=20,
    )
    ctx = reg_cmd.RegistrationCommandContext(
        proxy_pool_values=lambda _a: [],
        load_mailbox_pool=lambda _a: [],
        run_batch=lambda **_k: [],
        run_email=lambda **_k: {},
        build_session_file=lambda d: {"email": d["email"], "success": True, "access_token": d["access_token"]},
        save_results=lambda *_a, **_k: {},
        check_registered_promotions=lambda *_a, **_k: {},
        import_registered_accounts=lambda *_a, **_k: None,
        registration_phone_pool=lambda _a: None,
        upsert_account=lambda _d, *, json_path=None: True,
        database_path=lambda: tmp_path / "a.sqlite3",
        runtime_file=lambda name: tmp_path / name,
        runtime_config=cfg,
    )
    data = {"success": True, "email": "fresh@example.test", "access_token": "at-1", "at_probe": {"status_code": 200}}
    with patch(
        "sms_tool.accounts.account_health_queue.enqueue_post_registration_checks",
        return_value=[],
    ) as enqueue:
        reg_cmd.persist_registration_result(args, data, tmp_path, ctx)
    assert enqueue.call_args.kwargs["include_deep_liveness"] is False


def test_preflight_cache_isolates_rotated_sticky_sessions():
    from sms_tool.registration import preflight as rp

    rp.clear_preflight_cache()
    calls = {"n": 0}

    class FakeSession:
        def __init__(self):
            self.proxies = {}

        def close(self):
            pass

    def fake_req(_session, _method, _url, **_kwargs):
        calls["n"] += 1
        return SimpleNamespace(status_code=200, text="", headers={})

    p1 = "socks5://user-demo-region-us-sess-111111-sessTime-10:pw@gate-us.example:8668"
    p2 = "socks5://user-demo-region-us-sess-222222-sessTime-10:pw@gate-us.example:8668"
    with (
        patch.object(rp, "_transport_session", lambda: FakeSession()),
        patch.object(rp, "request_with_retry", side_effect=fake_req),
        patch.object(
            rp,
            "auth_fingerprint_capabilities",
            return_value={"configured": ["chrome146"], "available": ["chrome146"], "missing": []},
        ),
        patch.object(rp, "_sentinel_frame_version", return_value="sv-test"),
        patch.object(rp, "auth_impersonate", return_value="chrome146"),
        patch.object(rp, "current_auth_fingerprint", return_value={"impersonate": "chrome146"}),
    ):
        r1 = rp.registration_network_preflight(p1, proxy_attempts=1, use_cache=True)
        r2 = rp.registration_network_preflight(p2, proxy_attempts=1, use_cache=True)
        assert r1["ok"] is True and r2["ok"] is True
        assert "proxy" not in r2  # must not overwrite p2 with p1's rotated session
        # Sticky session ids can map to different exits; each session gets its
        # own three-check preflight instead of inheriting the first session's
        # Cloudflare verdict.
        assert calls["n"] == 6

        rp.invalidate_preflight_cache(p2)
        rp.registration_network_preflight(p1, proxy_attempts=1, use_cache=True)
        assert calls["n"] == 9
    rp.clear_preflight_cache()


def test_geo_resolver_gateway_verify_cache_reuses_confirmed_region_and_rejects_mismatch():
    from sms_tool.geo.resolver import GeoResolver, ProxyGeo

    probed: list[str] = []

    def matching_probe(key, **_kwargs):
        probed.append(key)
        return ProxyGeo(ip="1.2.3.4", country="US", source="probe")

    resolver = GeoResolver(probe=matching_probe)
    p1 = "socks5://user-demo-region-us-sess-111111-sessTime-10:pw@gate-us.example:8668"
    p2 = "socks5://user-demo-region-us-sess-222222-sessTime-10:pw@gate-us.example:8668"
    g1 = resolver.resolve(p1, hint="US", verify_hint=True, need_timezone=False)
    g2 = resolver.resolve(p2, hint="US", verify_hint=True, need_timezone=False)
    assert g1.country == "US" and g2.country == "US"
    assert g2.source == "cache"
    assert len(probed) == 1

    # When measured country disagrees with hint, gateway cache must NOT suppress probes.
    mismatch_probed: list[str] = []

    def mismatch_probe(key, **_kwargs):
        mismatch_probed.append(key)
        return ProxyGeo(ip="5.6.7.8", country="DE", source="probe")

    mismatch_resolver = GeoResolver(probe=mismatch_probe)
    m1 = mismatch_resolver.resolve(p1, hint="US", verify_hint=True, need_timezone=False)
    m2 = mismatch_resolver.resolve(p2, hint="US", verify_hint=True, need_timezone=False)
    assert m1.country == "DE" and m2.country == "DE"
    assert len(mismatch_probed) == 2


def test_session_builder_and_store_strip_marketing_eligibility_and_nested_raw_json():
    from sms_tool.session.builder import build_session_file
    from sms_tool.session.refresh import _merge_refreshed_session
    from sms_tool.store.normalize import _compact_session_payload

    heavy_auth = {
        "accessToken": "at_1",
        "account": {"planType": "free"},
        "marketingEligibility": {"blob": "x" * 40000},
    }
    built = build_session_file({"email": "u@example.test", "access_token": "at_1", "auth_session": heavy_auth})
    assert "marketingEligibility" not in built["auth_session"]
    assert built["auth_session"]["account"] == {"planType": "free"}

    refreshed = _merge_refreshed_session({}, "u@example.test", heavy_auth, "at_2", "", "c=1")
    assert "marketingEligibility" not in refreshed["auth_session"]

    compacted = _compact_session_payload({"email": "u@example.test", "raw_json": "{}", "auth_session": heavy_auth})
    assert "raw_json" not in compacted
    assert "marketingEligibility" not in compacted["auth_session"]


def test_auth_flow_rotates_sticky_proxy_once_on_pre_auth_transport_drop():
    from sms_tool.registration import auth_stages

    p0 = "socks5://user-demo-region-us-sess-111111-sessTime-10:pw@gate-us.example:8668"
    seen_proxies: list[str] = []

    class FakeSession:
        def __init__(self):
            self.proxies = {"http": p0, "https": p0}

    def fake_request(session, _method, url, **_kwargs):
        seen_proxies.append(session.proxies["https"])
        if len(seen_proxies) == 1:
            raise ConnectionError("curl: (56) Proxy CONNECT aborted")
        return SimpleNamespace(status_code=200, text='{"csrfToken":"tok"}')

    runtime = RegistrationRuntimeState(
        proxy=p0,
        session=FakeSession(),
        chat_base="https://chatgpt.com",
        auth_base="https://auth.openai.com",
        registration_mode="passwordless",
        device_id="did-1",
        session_logging_id="log-1",
        flow_invocation_id="flow-1",
    )
    ops = SimpleNamespace(
        request_with_retry=fake_request,
        chatgpt_headers=lambda *a, **k: {},
        nextauth_headers=lambda *a, **k: {},
        auth_impersonate=lambda: "chrome146",
    )
    wf = SimpleNamespace(r=ops, runtime=runtime, _reference_lane_active=lambda: False)
    resp = auth_stages._prime_and_fetch_csrf(wf)
    assert resp.status_code == 200
    assert runtime.proxy != p0
    assert "-region-us-sess-" in runtime.proxy
    assert seen_proxies[0] == p0
    assert seen_proxies[1] == runtime.proxy


def test_recover_created_account_session_retries_once_when_cookie_present_but_at_empty():
    from sms_tool.registration import account_stages

    fetch_calls = {"n": 0}

    def fake_fetch(_session, _chat_base, _headers):
        fetch_calls["n"] += 1
        return {"body": {"accessToken": "recovered_at"}}

    runtime = RegistrationRuntimeState(
        create_ok=True,
        existing_account=False,
        access_token="",
        session=SimpleNamespace(),
        chat_base="https://chatgpt.com",
        base_headers={},
    )
    ops = SimpleNamespace(
        _fetch_auth_session=fake_fetch,
        _auth_session_access_token=lambda body: str((body or {}).get("accessToken") or ""),
    )
    wf: Any = SimpleNamespace(r=ops, runtime=runtime)
    with (
        patch.object(account_stages.registration_checkpoint, "has_nextauth_session_cookie", return_value=True),
        patch.object(account_stages, "cancellable_sleep", lambda _s: None),
    ):
        account_stages._recover_created_account_session(wf)
        # Second call must not retry again (bounded to once)
        runtime.access_token = ""
        account_stages._recover_created_account_session(wf)
    assert fetch_calls["n"] == 1


def test_recover_created_account_session_propagates_the_relogin_failure_cause():
    """The recovery lane's own error must reach ``existing_login_error``.

    Without it the failure collapses to ``missing_auth_session_access_token``
    (``auth_state``, retryable), so the batch retried the same account and the
    audit blamed a code symptom instead of the ``/about-you`` landing.
    """
    from sms_tool.registration import account_stages

    recover = Mock(
        return_value={
            "ok": False,
            "error": "existing_login_landed_on_profile_step:https://auth.openai.com/about-you",
        }
    )
    runtime = RegistrationRuntimeState(
        create_ok=True,
        existing_account=False,
        access_token="",
        session=SimpleNamespace(),
        chat_base="https://chatgpt.com",
        base_headers={},
        username="user@example.com",
        mailbox=object(),
        proxy="",
        device_id="did",
        auth_base="https://auth.openai.com",
    )
    ops = SimpleNamespace(
        _fetch_auth_session=Mock(),
        _auth_session_access_token=lambda body: "",
        _create_account_continue_url=lambda data: "",
        _login_existing_account_with_email_otp=recover,
        _set_oai_did_cookie=Mock(),
        _stored_registration_totp=Mock(return_value=""),
        _sanitize_text=lambda text: str(text),
    )
    wf: Any = SimpleNamespace(r=ops, runtime=runtime, _install_edge_challenge_hook=Mock())
    with (
        patch.object(account_stages.registration_checkpoint, "has_nextauth_session_cookie", return_value=False),
        patch.object(account_stages, "_new_registration_session", Mock(return_value=object())),
    ):
        account_stages._recover_created_account_session(wf)

    recover.assert_called_once()
    assert runtime.existing_login_error.startswith("existing_login_landed_on_profile_step")


def test_account_pipeline_timing_and_router_remail_default_timeout():
    from sms_tool.mailbox import router as mailbox_router

    per_acct = reg_cmd._account_pipeline_timing(
        {"timing": {"total_seconds": 64.25}},
        {"mailbox_load_seconds": 1.5, "registration_batch_seconds": 1800.0, "total_seconds": 1801.5},
    )
    assert per_acct == {"mailbox_load_seconds": 1.5, "registration_batch_seconds": 64.25, "total_seconds": 65.75}

    seen_timeouts: list[int] = []

    def fake_poller(_mailbox, **kwargs):
        seen_timeouts.append(kwargs["timeout"])
        return "123456"

    with (
        patch.object(mailbox_router.mailbox_strategies, "resolve_otp_poller", return_value=fake_poller),
        patch.object(mailbox_router, "mailbox_proxy_candidates", return_value=[]),
        patch.object(mailbox_router, "resolve_mailbox_proxy", return_value=None),
    ):
        mailbox_router.poll_email_otp(SimpleNamespace(provider="remail"))
        mailbox_router.poll_email_otp(SimpleNamespace(provider="icloud_url"))
        mailbox_router.poll_email_otp(SimpleNamespace(provider="remail"), timeout=0)
    assert seen_timeouts == [
        mailbox_router.DEFAULT_REMAIL_OTP_TIMEOUT_SECONDS,
        mailbox_router.DEFAULT_ICLOUD_OTP_TIMEOUT_SECONDS,
        0,
    ]


def test_persist_registration_result_skips_deep_liveness_for_response_access_token_probe(tmp_path):
    from sms_tool.config import current_config_data

    cfg = {
        **dict(current_config_data()),
        "storage": {"sqlite_path": str(tmp_path / "a.sqlite3")},
        "account_health": {"post_registration_enabled": True},
    }
    args = SimpleNamespace(
        registration_batch_id="dedup-response-shape",
        check_promotion_after_registration=False,
        import_cpa=False,
        workers=1,
        proxy=None,
        refresh_timeout=20,
    )
    ctx = reg_cmd.RegistrationCommandContext(
        proxy_pool_values=lambda _a: [],
        load_mailbox_pool=lambda _a: [],
        run_batch=lambda **_k: [],
        run_email=lambda **_k: {},
        build_session_file=lambda d: {"email": d["email"], "success": True, "access_token": d["access_token"]},
        save_results=lambda *_a, **_k: {},
        check_registered_promotions=lambda *_a, **_k: {},
        import_registered_accounts=lambda *_a, **_k: None,
        registration_phone_pool=lambda _a: None,
        upsert_account=lambda _d, *, json_path=None: True,
        database_path=lambda: tmp_path / "a.sqlite3",
        runtime_file=lambda name: tmp_path / name,
        runtime_config=cfg,
    )
    # Real finalize.py shape has response.access_token_probe (not top-level at_probe).
    data_resp = {
        "success": True,
        "email": "resp-probe@example.test",
        "access_token": "at-resp",
        "response": {"access_token_probe": {"status_code": 200}},
    }
    data_quota = {
        "success": True,
        "email": "quota-probe@example.test",
        "access_token": "at-quota",
        "quota": {"last_result": {"status_code": 200}},
    }
    with patch(
        "sms_tool.accounts.account_health_queue.enqueue_post_registration_checks",
        return_value=[],
    ) as enqueue:
        reg_cmd.persist_registration_result(args, data_resp, tmp_path, ctx)
        assert enqueue.call_args.kwargs["include_deep_liveness"] is False
        reg_cmd.persist_registration_result(args, data_quota, tmp_path, ctx)
        assert enqueue.call_args.kwargs["include_deep_liveness"] is False


def test_account_identity_parses_and_restores_ipoasis_sess_python_and_rust():
    from sms_tool.accounts import account_identity as ai

    p1 = "http://user-region-us-sess-abc12345-sessTime-10:pw@gate-us.example:8668"
    p2 = "http://user-region-us-sess-xyz98765-sessTime-10:pw@gate-us.example:8668"
    # Native Rust and Python fallback must agree on IPOasis -sess- egress keys.
    assert ai.proxy_egress_key(p1) == "http://gate-us.example:8668|sid=abc12345"
    assert ai.proxy_egress_key(p2) == "http://gate-us.example:8668|sid=xyz98765"
    with patch.object(ai, "_NATIVE_PROXY_EGRESS_KEY", None):
        assert ai.proxy_egress_key(p1) == "http://gate-us.example:8668|sid=abc12345"

    ident = ai.create_registration_identity(p1, pool_index=0, fingerprint_key="chrome131")
    affinity = ident["proxy_affinity"]
    assert affinity["pool_index"] == 0
    assert affinity["session_kind"] == "username_sid"
    assert affinity["session_id"] == "abc12345"
    restored = ai.resolve_account_proxy(
        {"identity_context": ident},
        config={"proxy": {"pool": [p2]}},
    )
    assert restored == p1


def test_pool_index_zero_preserved_in_finalize_and_browser_audit():
    from sms_tool.registration import finalize as reg_finalize
    from sms_tool.registration_drivers.browser_flow import session as bf_session

    assert bf_session._safe_proxy_audit({"pool_index": 0})["pool_index"] == 0
    assert bf_session._safe_proxy_audit({})["pool_index"] == -1

    s = RegistrationRuntimeState(
        success=True,
        username="zero@example.test",
        proxy="http://user-region-us-sess-abc123-sessTime-10:pw@gate-us.example:8668",
        access_token="at-0",
        auth_body={},
        auth_session={"cookie_header": ""},
        at_probe={"status_code": 200},
        device_id="did-0",
        session_logging_id="log-0",
        twofa_result={"ok": False},
    )
    ops = SimpleNamespace(
        _oauth_result_summary=lambda _v: {},
        _mailbox_snapshot=lambda _v: {},
        _timing_summary=lambda: {"total_seconds": 1.0, "steps": {}},
        _retain_registration_checkpoint=lambda *_a: False,
    )
    wf: Any = SimpleNamespace(
        r=ops,
        runtime=s,
        config={},
        proxy_metadata={"pool_index": 0, "expected_country": "US", "actual_country": "US", "scheme": "http"},
        device_identity={},
        post_process_result=None,
        persistence=SimpleNamespace(clear_checkpoint=lambda *_a, **_k: None),
        machine=SimpleNamespace(transition=lambda *_a: None, snapshot=lambda: {}),
        _fingerprint_geo_metadata=lambda: {},
        _persist_checkpoint=lambda *_a: None,
    )
    result = reg_finalize.finalize(wf)
    assert result["identity_context"]["proxy_affinity"]["pool_index"] == 0
    assert result["identity_context"]["proxy_affinity"]["session_id"] == "abc123"


def test_preflight_singleflight_coalesces_concurrent_misses_and_touch_extends_ttl():
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time as _time
    from sms_tool.registration import preflight as rp

    rp.clear_preflight_cache()
    barrier = threading.Barrier(3)
    calls = {"n": 0}
    lock = threading.Lock()

    class FakeSession:
        def __init__(self):
            self.proxies = {}

        def close(self):
            pass

    def fake_req(_session, _method, _url, **_kwargs):
        with lock:
            calls["n"] += 1
        _time.sleep(0.03)
        return SimpleNamespace(status_code=200, text="", headers={})

    # Singleflight is per proxy identity; use the same sticky session for all
    # followers so they legitimately coalesce into one three-check probe.
    proxies = ["http://user-region-us-sess-000001-sessTime-10:pw@gate-us.example:8668"] * 3

    def worker(p: str) -> dict:
        barrier.wait(timeout=5.0)
        return rp.registration_network_preflight(p, proxy_attempts=1, use_cache=True)

    with (
        patch.object(rp, "_transport_session", lambda: FakeSession()),
        patch.object(rp, "request_with_retry", side_effect=fake_req),
        patch.object(rp, "auth_fingerprint_capabilities", lambda: {"missing": []}),
        patch.object(rp, "curl_cffi_capabilities", lambda: {"version_ok": True}),
    ):
        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(worker, proxies))
    assert all(r["ok"] for r in results)
    # Singleflight: 1 preflight (3 checks) instead of 3 concurrent preflights (9 checks).
    assert calls["n"] == 3
    with rp._PREFLIGHT_CACHE_LOCK:
        before = next(iter(rp._PREFLIGHT_CACHE.values()))[0]
    _time.sleep(0.02)
    rp.touch_preflight_cache(proxies[1])
    with rp._PREFLIGHT_CACHE_LOCK:
        after = next(iter(rp._PREFLIGHT_CACHE.values()))[0]
    assert after > before
    rp.clear_preflight_cache()


def test_geo_resolver_and_phone_proxy_singleflight_coalesce_gateway_probes(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    import time as _time
    from sms_tool.geo.resolver import GeoResolver, ProxyGeo
    from sms_tool.phone import phone_proxy

    # 1. GeoResolver gateway verify singleflight
    geo_calls = {"n": 0}
    geo_lock = threading.Lock()
    geo_barrier = threading.Barrier(3)

    def slow_geo(_proxy, **_kwargs):
        with geo_lock:
            geo_calls["n"] += 1
        _time.sleep(0.04)
        return ProxyGeo(ip="1.2.3.4", country="US", source="probe")

    resolver = GeoResolver(verify_hint=True, probe=slow_geo)
    proxies = [f"http://user-region-us-sess-g{i:05d}-sessTime-10:pw@gate-us.example:8668" for i in range(3)]

    def run_geo(p: str) -> ProxyGeo:
        geo_barrier.wait(timeout=5.0)
        return resolver.resolve(p, hint="US")

    with ThreadPoolExecutor(max_workers=3) as pool:
        geos = list(pool.map(run_geo, proxies))
    assert [g.country for g in geos] == ["US", "US", "US"]
    assert geo_calls["n"] == 1

    # 2. phone_proxy.probe_proxy keeps sticky sessions isolated
    probe_calls = {"n": 0}
    probe_lock = threading.Lock()
    probe_barrier = threading.Barrier(3)

    def slow_live(_proxy, expected_country=""):
        with probe_lock:
            probe_calls["n"] += 1
        _time.sleep(0.04)
        return {"ok": True, "ip": "1.2.3.4", "country_code": expected_country or "US", "country": "United States"}

    cache_file = tmp_path / "phone_proxy_probe_cache.json"
    with (
        patch.object(phone_proxy, "_cache_path", return_value=cache_file),
        patch.object(phone_proxy, "_TRANSIENT_CACHE", {}),
        patch.object(phone_proxy, "_probe_proxy_live", side_effect=slow_live),
    ):

        def run_probe(p: str) -> dict:
            probe_barrier.wait(timeout=5.0)
            return phone_proxy.probe_proxy(p, "US", use_cache=True)

        with ThreadPoolExecutor(max_workers=3) as pool:
            probes = list(pool.map(run_probe, proxies))
    assert all(p["ok"] for p in probes)
    assert [p["proxy"] for p in probes] == proxies
    assert probe_calls["n"] == 3


def test_bootstrap_closes_before_sentinel_so_total_does_not_double_count():
    from dataclasses import replace
    import time as _time
    from sms_tool.registration import bootstrap_stages, orchestrator as reg_orch
    from sms_tool.registration.handlers import RegistrationEmailWorkflow
    from sms_tool.registration.state import PROTOCOL_PIPELINE, RegistrationStateMachine

    proxy = "http://user-region-us-sess-111111-sessTime-10:pw@gate-us.example:8668"
    ops = replace(
        reg_orch._email_registration_operations(),
        validate_config=lambda *_a, **_k: None,
        _resolve_proxy_scheme=lambda p, **_k: p,
        registration_network_preflight=lambda **_k: {"ok": True, "proxy": proxy},
        ensure_mailbox_account=lambda m: m,
        set_fingerprint_geo=lambda *_a: None,
        snapshot_mailbox_message=lambda *_a, **_k: None,
    )
    wf = RegistrationEmailWorkflow(
        RegistrationStateMachine(lambda *_: None),
        operations=ops,
    )
    wf.r._tl().clear()
    wf.config = {"chatgpt": {"auth_base_url": "https://auth.openai.com", "chat_base_url": "https://chatgpt.com"}}
    wf.input_mailbox = SimpleNamespace(email="boot@example.test", provider="remail")
    wf.input_proxy = proxy

    def slow_sentinel() -> None:
        _time.sleep(0.06)

    def slow_identity() -> None:
        _time.sleep(0.06)

    wf.extract_sentinel = slow_sentinel
    wf.prepare_identity = slow_identity
    with (
        patch.object(bootstrap_stages.registration_checkpoint, "load_resumable_checkpoint", return_value=None),
        patch.object(wf, "_persist_checkpoint", lambda *_a: None),
    ):
        # The two stages moved from bootstrap into PROTOCOL_PIPELINE (2026-12-31),
        # so the timing contract is now asserted over bootstrap + the pipeline's
        # first two declared steps.
        bootstrap_stages.run_bootstrap(wf)
        for step in PROTOCOL_PIPELINE[:2]:
            assert step.state is not None
            wf._run_stage(step.state, step.label, getattr(wf, step.method))

    timings = dict(wf.r._tl())
    assert set(timings.keys()) == {
        "0-Bootstrap",
        "0-Extract sentinel token",
        "1-Prepare registration identity",
    }
    assert timings["0-Extract sentinel token"] >= 0.05
    assert timings["1-Prepare registration identity"] >= 0.05
    # 0-Bootstrap must NOT include sentinel + identity (>= 0.12s).
    assert timings["0-Bootstrap"] < 0.05


def test_batch_runner_forwards_explicit_batch_id_to_environment_lease():
    from sms_tool.registration import batch_runner

    seen_batch_ids: list[str] = []

    def fake_hold(_proxy, *, account_ref, batch_id):
        seen_batch_ids.append(batch_id)
        return {}

    mb = SimpleNamespace(email="bid@example.test", provider="remail")
    with (
        patch.object(batch_runner, "ensure_batch_sentinel_readiness", return_value="local"),
        patch.object(batch_runner, "_drop_already_registered", side_effect=lambda items: (items, [], [])),
        patch.object(batch_runner, "_hold_environment_lease", side_effect=fake_hold),
        patch.object(batch_runner, "_release_environment_lease", lambda *_a: None),
        patch.object(batch_runner, "select_registration_proxy_pool", lambda pool, fallback=None: list(pool or [])),
    ):
        batch_runner.run_batch_impl(
            count=1,
            proxy="http://user:pw@gw.example:8000",
            proxy_pool=["http://user:pw@gw.example:8000"],
            mailboxes=[mb],
            workers=1,
            batch_id="target_at200_explicit_123",
            run_email_func=lambda **_k: {"success": True, "email": "bid@example.test"},
        )
    assert seen_batch_ids == ["target_at200_explicit_123"]


def test_select_static_pool_publishes_verified_gateway_geo_to_shared_resolver():
    from sms_tool.geo import reset_shared_geo_resolver, shared_geo_resolver
    from sms_tool.registration import batch_runner

    reset_shared_geo_resolver()
    p1 = "http://user-region-us-sess-111111-sessTime-10:pw@gate-us.example:8668"
    p2 = "http://user-region-us-sess-222222-sessTime-10:pw@gate-us.example:8668"
    p3 = "http://user-region-us-sess-333333-sessTime-10:pw@gate-us.example:8668"
    with (
        patch.object(
            batch_runner,
            "probe_proxy_with_scheme_detection",
            side_effect=lambda proxy, expected, use_cache=True: {
                "ok": True,
                "proxy": proxy,
                "country_code": "US",
                "ip": "1.2.3.4",
            },
        ),
        patch.object(batch_runner, "ProxyHealthTracker") as tracker_cls,
    ):
        tracker = tracker_cls.return_value
        tracker.rank.side_effect = lambda items: list(items)
        batch_runner._select_static_registration_pool([p1, p2])

    geo_probe_calls = {"n": 0}

    def fail_if_probed(*_a, **_k):
        geo_probe_calls["n"] += 1
        raise AssertionError("should have hit gateway geo cache seeded by startup pool probe")

    resolved = shared_geo_resolver().resolve(p3, hint="US", verify_hint=True, probe=fail_if_probed)
    assert resolved.country == "US"
    assert resolved.source == "cache"
    assert geo_probe_calls["n"] == 0
    reset_shared_geo_resolver()


def test_async_promotion_queue_disables_ipc_events_and_preflights_once():
    calls: list[dict[str, Any]] = []

    def fake_check_promotions(emails, *, emit_batch_events=True, skip_preflight=False, **_k):
        calls.append(
            {
                "emails": list(emails),
                "emit_batch_events": emit_batch_events,
                "skip_preflight": skip_preflight,
            }
        )
        return {
            "ok": True,
            "results": [{"email": emails[0], "promotion_status": "Free·无优惠", "promotion_state": "free"}],
        }

    ctx = cast(
        "RegistrationCommandContext",
        SimpleNamespace(
            check_registered_promotions=fake_check_promotions,
        ),
    )
    args = SimpleNamespace(check_promotion_after_registration=True, refresh_timeout=20)
    m1: dict[str, Any] = {}
    m2: dict[str, Any] = {}
    with reg_cmd.AsyncPromotionQueue(args, ctx, max_workers=1) as queue:
        assert queue.submit("one@example.test", m1) is True
        assert queue.submit("two@example.test", m2) is True
        assert queue.drain() == 2

    assert len(calls) == 2
    assert calls[0]["emit_batch_events"] is False
    assert calls[0]["skip_preflight"] is False
    assert calls[1]["emit_batch_events"] is False
    assert calls[1]["skip_preflight"] is True


def test_send_email_otp_reuses_passwordless_send_client_auth_session():
    from sms_tool.registration import otp_stages

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "oai-client-auth-session": {
                    "passwordless_email_otp_send_pending": False,
                    "email_verification_mode": "passwordless_signup",
                }
            }

    session = SimpleNamespace(cookies=SimpleNamespace(get=lambda _name: None))
    state = RegistrationRuntimeState(
        username="otp@example.test",
        auth_base="https://auth.openai.com",
        base_headers={},
        session=session,
        proxy="",
    )
    dump_calls = {"n": 0}

    def fake_dump(*_a, **_k):
        dump_calls["n"] += 1
        return {"client_auth_session_keys": ["workspace"]}

    ops = SimpleNamespace(
        request_with_retry=Mock(return_value=FakeResp()),
        _json_or_raw=lambda r, limit=500: r.json(),
        auth_impersonate=lambda: "chrome136",
        openai_auth_headers=lambda *_a, **_k: {},
        _email_otp_send_url=lambda _reg: "https://auth.openai.com/email-verification",
        _fetch_client_auth_session_dump=fake_dump,
        _resolve_otp_send_mode=lambda *_a, **_k: "resend",
    )
    wf = SimpleNamespace(
        r=ops,
        runtime=state,
        config={"registration": {"passwordless_explicit_send_otp": True}},
        _password_lane_active=lambda: False,
        _issue_sentinel=lambda *_a, **_k: SimpleNamespace(token="sent-tok"),
        _abort=lambda reason: (_ for _ in ()).throw(AssertionError(f"unexpected abort: {reason}")),
        _persist_checkpoint=Mock(),
        _install_edge_challenge_hook=Mock(),
    )

    otp_stages.send_email_otp(cast("RegistrationWorkflow", wf))
    assert dump_calls["n"] == 0
    assert state.otp_send_dump.get("client_auth_session_keys")


def test_extract_sentinel_skips_post_sentinel_think_stage_in_rust_runner_mode():
    from sms_tool.registration import identity_stages

    think_stages: list[str] = []

    for backend in ("node_sdk", "legacy"):
        think_stages.clear()
        state = RegistrationRuntimeState(username="sent@example.test", proxy="")
        ops = SimpleNamespace(
            _extract_sentinel=lambda **_k: {"oai_did": "did-legacy", "sentinel_source": "legacy"},
            _sentinel_device_id=lambda data: str((data or {}).get("oai_did") or ""),
            think_stage=lambda name, *_a, **_k: think_stages.append(name),
        )
        wf = SimpleNamespace(
            r=ops,
            runtime=state,
            config={},
            input_sentinel=None,
            browser_headless=True,
            _device_context=lambda _u: {"device_id": "did-rust"},
            _abort=lambda reason: (_ for _ in ()).throw(AssertionError(f"unexpected abort: {reason}")),
        )
        with patch("sms_tool.sentinel.sentinel_backend", return_value=backend):
            identity_stages.extract_sentinel(cast("RegistrationWorkflow", wf))
        if backend == "node_sdk":
            assert think_stages == []
        else:
            assert think_stages == ["post_sentinel"]


def test_registration_think_stage_interrupts_promptly_on_cancel():
    import pytest

    from sms_tool.registration import cancel, orchestrator

    cancel.clear_registration_cancel()
    try:
        cancel.request_registration_cancel()
        t0 = time.monotonic()
        with pytest.raises(cancel.RegistrationCancelled):
            orchestrator._registration_think_stage(
                "post_sentinel",
                {"registration": {"humanize": {"enabled": True, "factor": 1.0}}},
            )
        assert time.monotonic() - t0 < 1.0
    finally:
        cancel.clear_registration_cancel()


def test_prune_stale_registration_checkpoints_respects_stage_ttls(tmp_path):
    from sms_tool.store import checkpoints

    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }
    assert checkpoints.DEFAULT_PRE_CREATE_CHECKPOINT_TTL_SECONDS == 2 * 3600
    now = int(time.time())
    checkpoints.init_database(runtime_config=config)
    conn = checkpoints._connect(runtime_config=config)
    try:
        rows = [
            ("old-pre@example.test", "mailbox_ready", now - 3 * 3600),
            ("stale-auth-flow@example.test", "auth_flow", now - 2 * 86400),
            ("fresh-pre@example.test", "identity_ready", now - 30 * 60),
            ("old-post@example.test", "at_probe_pending", now - 40 * 86400),
            ("mid-post@example.test", "at_probe_pending", now - 10 * 86400),
        ]
        for email, state_name, ts in rows:
            conn.execute(
                """
                INSERT INTO registration_checkpoints (email, state, payload_json, updated_at)
                VALUES (?, ?, '{}', ?)
                """,
                (email, state_name, ts),
            )
        conn.commit()
    finally:
        conn.close()

    pruned = checkpoints.prune_stale_registration_checkpoints(runtime_config=config)
    assert pruned == 3

    conn = checkpoints._connect(runtime_config=config)
    try:
        remaining = {row[0] for row in conn.execute("SELECT email FROM registration_checkpoints").fetchall()}
    finally:
        conn.close()
    assert remaining == {"fresh-pre@example.test", "mid-post@example.test"}


def test_async_promotion_queue_preflight_lock_serializes_concurrent_workers():
    import threading

    lock = threading.Lock()
    calls: list[dict[str, Any]] = []

    def fake_check_promotions(emails, *, emit_batch_events=True, skip_preflight=False, **_k):
        if not skip_preflight:
            time.sleep(0.05)
        with lock:
            calls.append(
                {
                    "emails": list(emails),
                    "emit_batch_events": emit_batch_events,
                    "skip_preflight": skip_preflight,
                }
            )
        return {
            "ok": True,
            "results": [{"email": emails[0], "promotion_status": "Free·无优惠", "promotion_state": "free"}],
        }

    ctx = cast(
        "RegistrationCommandContext",
        SimpleNamespace(check_registered_promotions=fake_check_promotions),
    )
    args = SimpleNamespace(check_promotion_after_registration=True, refresh_timeout=20)
    with reg_cmd.AsyncPromotionQueue(args, ctx, max_workers=3) as queue:
        for i in range(3):
            assert queue.submit(f"concurrent-{i}@example.test", {}) is True
        assert queue.drain() == 3

    assert len(calls) == 3
    assert sum(1 for c in calls if c["skip_preflight"] is False) == 1
    assert sum(1 for c in calls if c["skip_preflight"] is True) == 2
    assert reg_cmd._promotion_queue_workers(SimpleNamespace(workers=1)) == 2
    assert reg_cmd._promotion_queue_workers(SimpleNamespace(workers=3)) == 3
    assert reg_cmd._promotion_queue_workers(SimpleNamespace(workers=8)) == 4


def test_protocol_finalize_and_persist_populate_registration_driver(tmp_path):
    from sms_tool.registration import finalize as reg_finalize

    s = RegistrationRuntimeState(
        success=True,
        username="drv@example.test",
        proxy="",
        access_token="at-drv",
        auth_body={},
        auth_session={"cookie_header": ""},
        at_probe={"status_code": 200},
        device_id="did-drv",
        session_logging_id="log-drv",
        twofa_result={"ok": False},
    )
    ops = SimpleNamespace(
        _oauth_result_summary=lambda _v: {},
        _mailbox_snapshot=lambda _v: {},
        _timing_summary=lambda: {"total_seconds": 1.0, "steps": {}},
        _retain_registration_checkpoint=lambda *_a: False,
    )
    wf: Any = SimpleNamespace(
        r=ops,
        runtime=s,
        config={},
        proxy_metadata={},
        device_identity={},
        post_process_result=None,
        persistence=SimpleNamespace(clear_checkpoint=lambda *_a, **_k: None),
        machine=SimpleNamespace(transition=lambda *_a: None, snapshot=lambda: {}),
        _fingerprint_geo_metadata=lambda: {},
        _persist_checkpoint=lambda *_a: None,
    )
    finalized = reg_finalize.finalize(wf)
    assert finalized["registration_driver"] == "protocol"

    from sms_tool.config import current_config_data

    cfg = {
        **dict(current_config_data()),
        "storage": {"sqlite_path": str(tmp_path / "drv.sqlite3")},
        "account_health": {"post_registration_enabled": False},
    }
    saved_payloads: list[dict[str, Any]] = []
    ctx = reg_cmd.RegistrationCommandContext(
        proxy_pool_values=lambda _a: [],
        load_mailbox_pool=lambda _a: [],
        run_batch=lambda **_k: [],
        run_email=lambda **_k: {},
        build_session_file=lambda d: (
            saved_payloads.append(dict(d)),
            {"email": d["email"], "success": True, "access_token": d["access_token"]},
        )[1],
        save_results=lambda *_a, **_k: {},
        check_registered_promotions=lambda *_a, **_k: {},
        import_registered_accounts=lambda *_a, **_k: None,
        registration_phone_pool=lambda _a: None,
        upsert_account=lambda _d, *, json_path=None: True,
        database_path=lambda: tmp_path / "drv.sqlite3",
        runtime_file=lambda name: tmp_path / name,
        runtime_config=cfg,
    )
    args = SimpleNamespace(
        registration_batch_id="drv-persist-check",
        registration_mode="protocol",
        registration_driver="",
        check_promotion_after_registration=False,
        import_cpa=False,
        workers=1,
        proxy=None,
        refresh_timeout=20,
    )
    data = {"success": True, "email": "drv@example.test", "access_token": "at-drv"}
    with patch("sms_tool.accounts.account_health_queue.enqueue_post_registration_checks", return_value=[]):
        reg_cmd.persist_registration_result(args, data, tmp_path, ctx)
    assert data["registration_driver"] == "protocol"
    assert saved_payloads and saved_payloads[0]["registration_driver"] == "protocol"


def test_plan_type_resolves_from_account_type_and_mark_promotion_status(tmp_path):
    import base64
    import json

    from sms_tool.store import accounts as store_accounts
    from sms_tool.store import markers as store_markers

    cfg = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "plan.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }
    payload_b64 = (
        base64.urlsafe_b64encode(json.dumps({"https://api.openai.com/auth": {"chatgpt_plan_type": "free"}}).encode())
        .decode()
        .rstrip("=")
    )
    jwt_token = f"hdr.{payload_b64}.sig"

    # 1. Registration payload carries hardcoded plan_type="unknown" while JWT gives "free"
    assert store_accounts.upsert_account(
        {
            "email": "plan-test@example.test",
            "success": True,
            "status": "registered",
            "plan_type": "unknown",
            "access_token": jwt_token,
        },
        runtime_config=cfg,
    )
    row = store_accounts.get_account_record("plan-test@example.test", runtime_config=cfg)
    assert row is not None
    assert row["account_type"] == "free"
    assert row["plan_type"] == "free"

    # 2. A later partial upsert with plan_type="unknown" does not clobber the known plan
    assert store_accounts.upsert_account(
        {"email": "plan-test@example.test", "success": True, "plan_type": "unknown"},
        runtime_config=cfg,
    )
    row2 = store_accounts.get_account_record("plan-test@example.test", runtime_config=cfg)
    assert row2 is not None and row2["plan_type"] == "free"

    # 3. mark_promotion_status syncs current_plan_type into accounts.plan_type
    assert store_markers.mark_promotion_status(
        "plan-test@example.test",
        promotion_status="Plus",
        promotion_result={"ok": True, "current_plan_type": "plus"},
        promotion_state="subscribed",
        runtime_config=cfg,
    )
    row3 = store_accounts.get_account_record("plan-test@example.test", runtime_config=cfg)
    assert row3 is not None and row3["plan_type"] == "plus"


def test_coupon_probe_retries_once_on_transient_transport_error_and_reuses_session(monkeypatch):
    from sms_tool.accounts import account_promotion

    attempts = {"team": 0}
    monkeypatch.setattr(account_promotion.time, "sleep", lambda _s: None)
    monkeypatch.setattr(account_promotion, "CFG", {})

    def fake_get(url, **_kwargs):
        if "team-1-month-free" in url:
            attempts["team"] += 1
            if attempts["team"] == 1:
                raise RuntimeError("Failed to perform, curl: (56) Proxy CONNECT aborted")
            return SimpleNamespace(status_code=200, json=lambda: {"coupon": "team-1-month-free", "state": "eligible"})
        if "check_coupon" in url:
            return SimpleNamespace(status_code=200, json=lambda: {"state": "ineligible"})
        return SimpleNamespace(
            status_code=200,
            json=lambda: {
                "accounts": {
                    "default": {
                        "account": {"plan_type": "free", "account_id": "acc-1"},
                        "entitlement": {"has_active_subscription": False},
                    }
                }
            },
        )

    with patch.object(account_promotion.curl_requests, "get", side_effect=fake_get):
        result = account_promotion.check_account_promotion(
            {"access_token": "at", "chatgpt_account_id": "acc-1"},
            proxy="http://exit.example:8080",
            coupon_probe=True,
            team_coupon_probe=True,
        )
    assert attempts["team"] == 2
    assert result["team_coupon"]["ok"] is True
    assert result["team_trial_eligible"] is True

    # Verify _promotion_http_session opens/closes one Session when curl_requests.get is unpatched
    created: list[Any] = []

    class _FakeSession:
        def __init__(self):
            self.closed = False
            created.append(self)

        def close(self):
            self.closed = True

    with patch.object(account_promotion.curl_requests, "Session", _FakeSession):
        with account_promotion._promotion_http_session(None) as sess:
            assert sess is created[0]
            assert sess.closed is False
        assert created[0].closed is True


def test_async_promotion_queue_unblocks_waiters_immediately_after_preflight():
    leader_probe_release = threading.Event()
    follower_started = threading.Event()
    calls: list[dict[str, Any]] = []
    lock = threading.Lock()

    def fake_check_promotions(emails, *, emit_batch_events=True, skip_preflight=False, on_preflight_done=None, **_k):
        with lock:
            calls.append({"email": emails[0], "skip_preflight": skip_preflight})
        if not skip_preflight:
            if on_preflight_done is not None:
                on_preflight_done()
            # Leader stays inside its account probe until follower proves it started concurrently!
            assert follower_started.wait(timeout=2.0), "follower blocked on leader's account probe"
            leader_probe_release.set()
        else:
            follower_started.set()
            leader_probe_release.wait(timeout=2.0)
        return {"ok": True, "results": [{"email": emails[0], "promotion_status": "Free·无优惠"}]}

    ctx = cast("RegistrationCommandContext", SimpleNamespace(check_registered_promotions=fake_check_promotions))
    args = SimpleNamespace(check_promotion_after_registration=True, refresh_timeout=20)
    with reg_cmd.AsyncPromotionQueue(args, ctx, max_workers=2) as queue:
        queue.submit("leader@example.test", {})
        queue.submit("follower@example.test", {})
        assert queue.drain() == 2

    assert sum(1 for c in calls if c["skip_preflight"] is False) == 1
    assert sum(1 for c in calls if c["skip_preflight"] is True) == 1

    # Guard against CLI wrapper stripping AsyncPromotionQueue keyword flags
    from sms_tool import cli

    forwarded: dict[str, Any] = {}

    def _capture(*args, **kwargs):
        forwarded.update(kwargs)
        return {"ok": True}

    cb = lambda: None
    with patch("sms_tool.commands.registration.check_registered_promotions", side_effect=_capture):
        cli._check_registered_promotions(
            ["a@example.test"],
            workers=1,
            emit_batch_events=False,
            skip_preflight=True,
            on_preflight_done=cb,
        )
    assert forwarded["emit_batch_events"] is False
    assert forwarded["skip_preflight"] is True
    assert forwarded["on_preflight_done"] is cb


def test_proxy_health_tracker_prunes_legacy_rows_without_updated_at(tmp_path):
    import json

    from sms_tool.proxy.health import ProxyHealthTracker

    now = time.time()
    path = tmp_path / "proxy_health.json"
    path.write_text(
        json.dumps(
            {
                "legacy-idle.example:8080": {"success": 12, "failure": 0, "cooldown_until": 0, "last_error": ""},
                "legacy-cooling.example:8080": {"success": 0, "failure": 3, "cooldown_until": now + 600},
                "recent.example:8080": {"success": 5, "failure": 0, "cooldown_until": 0, "updated_at": now - 60},
            }
        ),
        encoding="utf-8",
    )
    tracker = ProxyHealthTracker({}, path=path)
    tracker.record("http://fresh.example:8080", ok=True)

    stored = tracker._read()
    assert "legacy-idle.example:8080" not in stored
    assert "legacy-cooling.example:8080" in stored
    assert "recent.example:8080" in stored
    assert "fresh.example:8080" in stored


def test_select_registration_proxy_pool_stays_quiet_when_dynamic_generation_disabled(monkeypatch):
    import sms_tool.proxy.dynamic as dynamic
    from sms_tool.registration import batch_runner

    printed: list[str] = []
    monkeypatch.setattr(batch_runner, "safe_print", lambda msg, *_a, **_k: printed.append(str(msg)))

    monkeypatch.setattr(
        dynamic,
        "generate_pool_report",
        lambda config=None, **kwargs: dynamic.GenerationOutcome([], "disabled"),
    )
    selected = batch_runner.select_registration_proxy_pool(["http://static:1"])
    assert selected.dynamic_generation == {"used": False, "count": 0, "reason": "disabled"}
    assert not any("Dynamic proxy generation produced no eligible exit" in line for line in printed)

    monkeypatch.setattr(
        dynamic,
        "generate_pool_report",
        lambda config=None, **kwargs: dynamic.GenerationOutcome([], "asn_mismatch"),
    )
    batch_runner.select_registration_proxy_pool(["http://static:1"])
    assert any("asn_mismatch" in line for line in printed)


def test_follow_continue_url_skips_homepage_html_once_nextauth_session_cookie_set():
    from sms_tool.transport import http_utils

    seen_urls: list[str] = []

    class _FakeCookies:
        def __init__(self):
            self._items: dict[str, str] = {}

        def get_dict(self):
            return dict(self._items)

    session = SimpleNamespace(cookies=_FakeCookies())

    def fake_request(_sess, _method, url, **_kwargs):
        seen_urls.append(url)
        if "/api/auth/callback/openai" in url:
            session.cookies._items["__Secure-next-auth.session-token"] = "tok-123"
            return SimpleNamespace(status_code=302, url=url, headers={"Location": "/"}, text="")
        return SimpleNamespace(status_code=200, url=url, headers={}, text="<html>heavy homepage</html>")

    with (
        patch(
            "sms_tool.transport.http_utils.CFG",
            {"chatgpt": {"auth_base_url": "https://auth.test", "chat_base_url": "https://chat.test"}},
        ),
        patch("sms_tool.transport.http_utils.auth_impersonate", lambda: "chrome136"),
        patch("sms_tool.transport.http_utils.request_with_retry", side_effect=fake_request),
    ):
        resp = http_utils.follow_continue_url(
            session,
            "https://chat.test/api/auth/callback/openai?code=abc",
            {"User-Agent": "test"},
            referer="https://auth.test/about-you",
            label="Create account continue",
            stop_on_chat_session=True,
        )

    assert resp is not None and resp.status_code == 302
    assert seen_urls == ["https://chat.test/api/auth/callback/openai?code=abc"]


def test_poll_otp_with_settle_uses_progressive_initial_ramp_for_slow_interval(monkeypatch):
    from sms_tool.mailbox import poll as mailbox_poll

    sleeps: list[float] = []
    calls = {"n": 0}
    monkeypatch.setattr(mailbox_poll.time, "sleep", lambda s: sleeps.append(round(s, 3)))

    def fetch():
        calls["n"] += 1
        if calls["n"] >= 4:
            return {"otp": "654321", "received_ts": 100}
        return None

    code = mailbox_poll._poll_otp_with_settle(fetch, timeout=30, interval=2.0, settle_seconds=0.0, progressive=True)
    assert code == "654321"
    assert sleeps == [0.8, 1.2, 2.0]

    sleeps.clear()
    calls["n"] = 0
    code_fixed = mailbox_poll._poll_otp_with_settle(
        fetch, timeout=30, interval=2.0, settle_seconds=0.0, progressive=False
    )
    assert code_fixed == "654321"
    assert sleeps == [2.0, 2.0, 2.0]


def test_rola_proxy_affinity_restore_and_egress_key_keep_distinct_sessions():
    from sms_tool.accounts.account_identity import proxy_egress_key
    from sms_tool.proxy.routing import _restore_session, proxy_affinity

    p1 = "socks5h://SYNTHACCT7tbr_1-country-us:pw@gate.rola.vip:2000"
    p2 = "socks5h://SYNTHACCT7tbr_10-country-us:pw@gate.rola.vip:2000"
    aff1 = proxy_affinity(p1, pool_index=0)
    aff2 = proxy_affinity(p2, pool_index=9)
    assert aff1["session_kind"] == "rola_sid" and aff1["session_id"] == "1"
    assert aff2["session_kind"] == "rola_sid" and aff2["session_id"] == "10"
    assert _restore_session(p1, aff2) == p2
    assert proxy_egress_key(p1) == "socks5h://gate.rola.vip:2000|sid=1"
    assert proxy_egress_key(p2) == "socks5h://gate.rola.vip:2000|sid=10"
    with patch("sms_tool.accounts.account_identity._NATIVE_PROXY_EGRESS_KEY", None):
        assert proxy_egress_key(p1) == "socks5h://gate.rola.vip:2000|sid=1"
        assert proxy_egress_key(p2) == "socks5h://gate.rola.vip:2000|sid=10"


def test_resolve_proxy_scheme_caches_by_endpoint_and_respects_invalidation():
    from sms_tool.registration import preflight

    preflight.clear_scheme_cache()
    calls = {"n": 0}

    def fake_reachable(candidate: str, _url: str) -> bool:
        calls["n"] += 1
        return candidate.startswith("socks5h://")

    with patch.object(preflight, "_proxy_scheme_reachable", side_effect=fake_reachable):
        first = preflight._resolve_proxy_scheme("socks5h://u1:p@gw.rola.test:2000", use_cache=True)
        second = preflight._resolve_proxy_scheme("socks5h://u2:p@gw.rola.test:2000", use_cache=True)
        assert first == "socks5h://u1:p@gw.rola.test:2000"
        assert second == "socks5h://u2:p@gw.rola.test:2000"
        assert calls["n"] == 1
        preflight.invalidate_scheme_cache("socks5h://u1:p@gw.rola.test:2000")
        preflight._resolve_proxy_scheme("socks5h://u3:p@gw.rola.test:2000", use_cache=True)
        assert calls["n"] == 2
    preflight.clear_scheme_cache()


def test_pre_auth_retries_twice_and_resets_curl_handle_on_transport_drop():
    from sms_tool.registration import auth_stages

    p0 = "socks5h://SYNTHACCT7tbr_1-country-us:pw@gate.rola.vip:2000"
    resets = {"n": 0}
    calls = {"n": 0}

    class FakeCurl:
        def reset(self) -> None:
            resets["n"] += 1

    class FakeSession:
        def __init__(self) -> None:
            self.proxies = {"http": p0, "https": p0}
            self.curl = FakeCurl()

    def fake_request(_session, _method, url, **_kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise ConnectionError("curl: (35) Recv failure: Connection was reset")
        if url.endswith("/api/auth/csrf"):
            return SimpleNamespace(status_code=200, json=lambda: {"csrfToken": "ok"})
        return SimpleNamespace(status_code=200, text="ok")

    runtime = RegistrationRuntimeState(
        proxy=p0,
        session=FakeSession(),
        chat_base="https://chatgpt.com",
        auth_base="https://auth.openai.com",
        registration_mode="passwordless",
        device_id="did-1",
        session_logging_id="log-1",
        flow_invocation_id="flow-1",
    )
    ops = SimpleNamespace(
        request_with_retry=fake_request,
        chatgpt_headers=lambda *a, **k: {},
        nextauth_headers=lambda *a, **k: {},
        auth_impersonate=lambda: "chrome146",
    )
    wf = SimpleNamespace(r=ops, runtime=runtime, _reference_lane_active=lambda: False)
    resp = auth_stages._prime_and_fetch_csrf(wf)
    assert resp.status_code == 200
    assert resets["n"] == 2
    assert runtime.proxy != p0


def test_mailbox_no_code_circuit_breaker_in_batch_and_pulse():
    from sms_tool.kernel.circuit_breaker import BatchCircuitBreaker
    from sms_tool.registration.pulse import PulseConfig, run_pulse_batch

    breaker = BatchCircuitBreaker(threshold=3, mailbox_no_code_threshold=3)
    # Bare mailbox failures still do not trip the environment breaker
    for _ in range(5):
        assert breaker.record("mailbox") is False
    # Consecutive mailbox_side_no_code failures trip the dedicated counter
    assert breaker.record("mailbox", error="email_otp_poll_timeout:mailbox_side_no_code") is False
    assert breaker.record("mailbox", error="email_otp_poll_timeout:mailbox_side_no_code") is False
    assert breaker.record("mailbox", error="email_otp_poll_timeout:mailbox_side_no_code") is True
    assert breaker.tripped_class == "mailbox_no_code"
    assert breaker.consecutive == 3

    ran: list[int] = []
    results = run_pulse_batch(
        6,
        run_one_fn=lambda i: (
            ran.append(i) or i,
            {"success": False, "error": "email_otp_poll_timeout:mailbox_side_no_code"},
        ),
        workers=1,
        pulse_config=PulseConfig(
            enabled=True,
            wave_size=2,
            wave_delay_seconds=0,
            canary_enabled=False,
            mailbox_no_code_threshold=2,
        ),
    )
    assert ran == [0, 1]
    assert all(r["error"] == "mailbox_no_code_circuit_open" for r in results[2:])


def test_failure_audit_fields_populated_and_old_dead_end_pruned(tmp_path):
    from sms_tool.registration import finalize
    from sms_tool.registration.retry_guard import RegistrationRetryGuard, _STALE_DEAD_END_TTL_SECONDS

    wf: Any = SimpleNamespace(
        runtime=SimpleNamespace(proxy="socks5h://SYNTHACCT7tbr_1-country-us:pw@gate.rola.vip:2000"),
        input_proxy="",
    )
    result: dict[str, Any] = {"success": False, "error": "email_otp_poll_timeout:mailbox_side_no_code"}
    with (
        patch.object(finalize, "current_auth_fingerprint", return_value={"impersonate": "chrome152"}),
        patch.object(finalize, "_sentinel_version", return_value="20260810913b"),
    ):
        finalize.populate_failure_audit_fields(wf, result)
    assert result["auth_fingerprint_profile"] == "chrome152"
    assert result["registration_country"] == "US"
    assert result["sentinel_version"] == "20260810913b"

    guard = RegistrationRetryGuard({}, path=tmp_path / "guard.json")
    now = int(time.time())
    guard._write(
        {
            "ancient@example.com": {
                "dead_end": True,
                "dead_end_reason": "user_already_exists",
                "last_attempt_at": now - _STALE_DEAD_END_TTL_SECONDS - 100,
            },
            "recent@example.com": {
                "dead_end": True,
                "dead_end_reason": "user_already_exists",
                "last_attempt_at": now - 60,
            },
        }
    )
    guard.mark_dead_end("new@example.com", reason="user_already_exists")
    rows = guard._read()
    assert "ancient@example.com" not in rows
    assert "recent@example.com" in rows
    assert "new@example.com" in rows


def test_at_probe_complete_checkpoint_resumes_and_enrolls_2fa(monkeypatch):
    from sms_tool.registration import resume as registration_resume

    saved = {
        "email": "resume-2fa@example.test",
        "registration_state": "at_probe_complete",
        "access_token": "tok-live",
        "device_id": "did-resume",
        "auth_headers": {"user-agent": "ua"},
        "session_cookies": [{"name": "c1", "value": "v1", "domain": "chatgpt.com", "path": "/", "secure": True}],
    }

    class FakePersistence:
        def get_checkpoint(self, email, runtime_config=None):
            return {"state": "at_probe_complete", "payload": dict(saved)}

    loaded = checkpoint.load_resumable_checkpoint(FakePersistence(), "resume-2fa@example.test", {})
    assert loaded is not None
    assert loaded["access_token"] == "tok-live"

    fake_session = SimpleNamespace(cookies=SimpleNamespace(jar=CookieJar()))
    monkeypatch.setattr(registration_resume, "_new_registration_session", Mock(return_value=fake_session))

    stages: list[str] = []
    rt = RegistrationRuntimeState(
        username="resume-2fa@example.test",
        mailbox=SimpleNamespace(email="resume-2fa@example.test"),
        proxy="socks5h://127.0.0.1:1080",
    )

    def _run_stage(state, _label, handler):
        stages.append(state.value)
        return handler()

    wf: Any = SimpleNamespace(
        runtime=rt,
        input_mailbox=rt.mailbox,
        persistence=FakePersistence(),
        config={},
        enroll_2fa=True,
        r=SimpleNamespace(openai_auth_headers=Mock(return_value={})),
        _install_edge_challenge_hook=Mock(),
        _run_stage=_run_stage,
        probe_access_token=Mock(),
        _set_outcome=lambda: setattr(rt, "success", True),
        post_signup_warmup=Mock(),
        obtain_oauth_refresh_token=Mock(),
        enroll_totp=Mock(side_effect=lambda: setattr(rt, "totp_secret", "JBSWY3DPEHPK3PXP")),
        finalize=Mock(return_value={"success": True, "totp_secret": "JBSWY3DPEHPK3PXP"}),
    )

    res = registration_resume.resume_post_create(wf)
    assert res == {"success": True, "totp_secret": "JBSWY3DPEHPK3PXP"}
    assert stages == ["access_token_probe", "totp_enroll", "finalize"]
    assert rt.session is fake_session
    assert len(list(fake_session.cookies.jar)) == 1

    # Checkpoint payload round-trips totp_secret so a crash before finalize never loses it.
    payload_with_totp = checkpoint.build_checkpoint_payload(rt, lambda: {})
    assert payload_with_totp["totp_secret"] == "JBSWY3DPEHPK3PXP"
    restored = RegistrationRuntimeState()
    checkpoint.apply_resume_payload(restored, payload_with_totp)
    assert restored.totp_secret == "JBSWY3DPEHPK3PXP"


def test_batch_circuit_breaker_reclaims_parked_remail_mailboxes(monkeypatch, tmp_path):
    from sms_tool.mailbox import reclaim
    from sms_tool.mailbox.types import MailboxAccount
    from sms_tool.registration import batch_runner
    from sms_tool.registration.pulse import PulseConfig

    monkeypatch.setattr(batch_runner, "ensure_batch_sentinel_readiness", lambda _cfg, _drv: "local")
    monkeypatch.setattr(batch_runner, "select_registration_proxy_pool", lambda pool, _proxy: list(pool))
    monkeypatch.setattr(
        batch_runner,
        "CFG",
        {
            "email_registration": {"sentinel_prewarm_window": 0},
            "registration": {
                "batch_circuit_breaker_enabled": True,
                "batch_circuit_breaker_threshold": 5,
                "batch_mailbox_no_code_threshold": 2,
            },
        },
    )
    monkeypatch.setattr(
        "sms_tool.registration.pulse.PulseConfig.from_config",
        classmethod(lambda cls, _cfg: PulseConfig(enabled=False)),
    )

    for target_success in (0, 3):
        ledger = tmp_path / f"mailbox_reclaim_{target_success}.txt"
        monkeypatch.setattr(reclaim, "reclaim_pool_path", lambda _cfg=None, _ledger=ledger: _ledger)
        mailboxes = [
            MailboxAccount(
                email=f"parked{i}@example.test",
                provider="remail",
                token=f"svc-tok-{i}",
                order_no=f"OR{i}",
                purchase_id=str(100 + i),
            )
            for i in range(4)
        ]
        attempted: set[str] = set()

        def fake_run_email(**kwargs):
            mb = kwargs["mailbox"]
            attempted.add(mb.email)
            return {
                "success": False,
                "email": mb.email,
                "error": "email_otp_poll_timeout:mailbox_side_no_code",
                "failure_class": "mailbox",
                "retryable": False,
            }

        results = batch_runner.run_batch_impl(
            count=4,
            mailboxes=mailboxes,
            workers=1 if target_success == 0 else 2,
            max_attempts=1,
            retry_delay_seconds=0.0,
            run_email_func=fake_run_email,
            registration_driver="protocol",
            target_success=target_success,
        )

        assert any(r.get("batch_circuit_breaker_tripped") for r in results)
        saved_emails = reclaim.reclaimed_emails(ledger)
        unattempted = {mb.email for mb in mailboxes} - attempted
        assert unattempted
        # Every parked (unconsumed) mailbox must land in the reclaim ledger regardless of target_success.
        assert unattempted <= saved_emails
        if target_success == 0:
            assert unattempted == {"parked2@example.test", "parked3@example.test"}

    # Attempted mailbox_side_no_code failure also lands in the reclaim ledger via record_failed_mailbox_purchase.
    from sms_tool.registration.result import record_failed_mailbox_purchase

    no_code_ledger = tmp_path / "mailbox_reclaim_nocode.txt"
    monkeypatch.setattr(reclaim, "reclaim_pool_path", lambda _cfg=None: no_code_ledger)
    fake_wf = SimpleNamespace(
        runtime=SimpleNamespace(
            mailbox=MailboxAccount(
                email="nocode@example.test",
                provider="remail",
                token="svc-tok-nocode",
                order_no="OR-NC",
                purchase_id="777",
            )
        ),
        config={},
    )
    status = record_failed_mailbox_purchase(
        fake_wf,
        {"failure_class": "mailbox", "error": "email_otp_poll_timeout:mailbox_side_no_code"},
    )
    assert status == reclaim.STATUS_RECORDED
    assert "nocode@example.test" in reclaim.reclaimed_emails(no_code_ledger)


def test_otp_validate_409_recovers_when_session_already_advanced_to_about_you():
    from sms_tool.registration import otp_stages

    class _AbortExc(RuntimeError):
        pass

    advanced_dump = {
        "client_auth_session_keys": [
            "about_you_training_disclaimer_variant",
            "email_verification_mode",
            "passwordless_email_otp_send_pending",
        ],
        "signals": {
            "client_auth_session.passwordless_email_otp_send_pending": False,
        },
    }
    error_409 = {
        "endpoint": "/api/accounts/email-otp/validate",
        "status": 409,
        "body": {"error": {"code": "invalid_state", "message": "Your sign-in session is no longer valid."}},
    }

    def _make_wf(dump_payload, probe_response):
        rt = RegistrationRuntimeState(
            auth_base="https://auth.openai.com",
            base_headers={"User-Agent": "test"},
            email_code="123456",
            document_navigation_id="nav-1",
            session=SimpleNamespace(),
        )
        follow_mock = Mock(return_value=probe_response)
        r_ops = SimpleNamespace(
            _validate_email_otp=Mock(return_value=(False, error_409)),
            _is_wrong_email_otp_code=Mock(return_value=False),
            _fetch_client_auth_session_dump=Mock(return_value=dump_payload),
            _follow_continue_url=follow_mock,
        )

        def _abort(msg):
            raise _AbortExc(msg)

        wf: Any = SimpleNamespace(runtime=rt, r=r_ops, config={}, _abort=_abort)
        return wf, follow_mock

    # 1. Session already carries about_you key & /about-you probe lands 200 -> recovers without aborting.
    wf_ok, follow_ok = _make_wf(
        advanced_dump,
        SimpleNamespace(status_code=200, url="https://auth.openai.com/about-you?auth_page=ok123"),
    )
    otp_stages.validate_email_otp(wf_ok)
    assert wf_ok.runtime.otp_data["recovered_from_409"] is True
    assert "/about-you" in wf_ok.runtime.otp_data["continue_url"]
    assert follow_ok.call_count == 1

    # 2. Dump lacks about_you marker -> aborts immediately without probing /about-you.
    wf_no_key, follow_no_key = _make_wf(
        {"client_auth_session_keys": ["email_verification_mode"], "signals": {}},
        SimpleNamespace(status_code=200, url="https://auth.openai.com/about-you"),
    )
    try:
        otp_stages.validate_email_otp(wf_no_key)
        raise AssertionError("expected abort when session did not advance")
    except _AbortExc as exc:
        assert "email_otp_validate:" in str(exc)
    assert follow_no_key.call_count == 0

    # 3. Dump has marker, but /about-you probe redirects away -> aborts safely.
    wf_redir, follow_redir = _make_wf(
        advanced_dump,
        SimpleNamespace(status_code=200, url="https://auth.openai.com/log-in"),
    )
    try:
        otp_stages.validate_email_otp(wf_redir)
        raise AssertionError("expected abort when /about-you probe redirected away")
    except _AbortExc as exc:
        assert "email_otp_validate:" in str(exc)
    assert follow_redir.call_count == 1


def test_drop_already_registered_prioritizes_fresh_mailboxes_over_repeat_failures(tmp_path):
    from sms_tool.registration import batch_runner
    from sms_tool.registration.retry_guard import RegistrationRetryGuard

    guard_path = tmp_path / "guard.json"
    guard = RegistrationRetryGuard(
        {"registration": {"retry_policy": {"cross_batch_cooldown_seconds": 60}}}, path=guard_path
    )
    # Record historical consecutive failures whose cooldown has already expired.
    guard.record(
        "chronic@example.invalid", failure_class="mailbox", error="email_otp_poll_timeout:mailbox_side_no_code"
    )
    guard.record(
        "chronic@example.invalid", failure_class="mailbox", error="email_otp_poll_timeout:mailbox_side_no_code"
    )
    guard.record(
        "chronic@example.invalid", failure_class="mailbox", error="email_otp_poll_timeout:mailbox_side_no_code"
    )
    guard.record("once@example.invalid", failure_class="mailbox", error="email_otp_poll_timeout:mailbox_side_no_code")
    # Expire chronic's cooldown so it stays eligible, just deprioritized behind untouched addresses.
    raw = guard._read()
    raw["chronic@example.invalid"]["cooldown_until"] = 1
    guard._write(raw)

    pool = [
        SimpleNamespace(email="chronic@example.invalid"),
        SimpleNamespace(email="once@example.invalid"),
        SimpleNamespace(email="fresh-a@example.invalid"),
        SimpleNamespace(email="fresh-b@example.invalid"),
    ]
    with (
        patch.object(batch_runner, "CFG", {"registration": {"skip_registered_mailboxes": True}}),
        patch.object(batch_runner, "get_account_records", return_value={}),
        patch.object(batch_runner, "get_registration_checkpoints", return_value={}),
        patch.object(batch_runner, "list_account_records", return_value=[]),
        patch.object(batch_runner, "RegistrationRetryGuard", lambda _cfg: guard),
    ):
        kept, skipped, skipped_dead = batch_runner._drop_already_registered(pool)

    assert skipped == []
    assert skipped_dead == []
    assert [mb.email for mb in kept] == [
        "fresh-a@example.invalid",
        "fresh-b@example.invalid",
        "once@example.invalid",
        "chronic@example.invalid",
    ]


def test_retry_guard_escalates_cooldown_on_repeat_mailbox_no_code(tmp_path):
    from sms_tool.registration.retry_guard import RegistrationRetryGuard

    guard = RegistrationRetryGuard(
        {"registration": {"retry_policy": {"cross_batch_cooldown_seconds": 1800}}},
        path=tmp_path / "guard.json",
        threshold=2,
    )
    email = "repeat@example.invalid"
    durations: list[int] = []
    for _ in range(6):
        guard.record(email, failure_class="mailbox", error="email_otp_poll_timeout:mailbox_side_no_code")
        row = guard._read()[email]
        until = int(row["cooldown_until"])  # type: ignore[arg-type]
        last = int(row["last_attempt_at"])  # type: ignore[arg-type]
        durations.append(max(0, until - last))

    assert durations == [0, 1800, 3600, 7200, 14400, 21600]
    assert guard.failure_counts() == {email: 6}


def test_interleave_by_exit_ip_spreads_collapsed_proxy_slots():
    from sms_tool.registration.batch_runner import _interleave_by_exit_ip

    proxies = ["p1", "p2", "p3", "p4", "p5"]
    ips = {"p1": "82.40.72.55", "p2": "82.40.72.55", "p3": "82.40.72.55", "p4": "24.181.220.174", "p5": "66.177.93.222"}
    assert _interleave_by_exit_ip(proxies, ips) == ["p1", "p4", "p5", "p2", "p3"]


def test_batch_runner_soft_rotates_away_from_no_code_slot_and_shared_exit_ip():
    from sms_tool.registration import batch_runner

    class _NoopGuard:
        def __init__(self, *_a, **_kw):
            pass

        def blocked_email_states(self):
            return {}

        def failure_counts(self):
            return {}

        def check(self, _email):
            return {"deferred": False, "dead_end": False, "quarantined": False}

        def record(self, *_a, **_kw):
            pass

    pool = [
        "http://slot-a.example.invalid:2000",
        "http://slot-b.example.invalid:2000",
        "http://slot-c.example.invalid:2000",
    ]
    # slot-a and slot-b collapsed onto the same exit IP; slot-c has a clean IP.
    exit_ip_map = {
        pool[0]: "82.40.72.55",
        pool[1]: "82.40.72.55",
        pool[2]: "66.177.93.222",
    }
    seen_proxies: list[str] = []
    seen_generations: list[int] = []

    def run_email(**kwargs):
        seen_proxies.append(str(kwargs["proxy"]))
        seen_generations.append(int(kwargs["proxy_metadata"]["rotation_generation"]))
        if len(seen_proxies) == 1:
            return {
                "success": False,
                "email": kwargs["mailbox"].email,
                "error": "email_otp_poll_timeout:mailbox_side_no_code",
                "failure_class": "mailbox",
            }
        return {"success": True, "email": kwargs["mailbox"].email}

    mailboxes = [SimpleNamespace(email=f"u{i}@example.invalid") for i in range(2)]
    with (
        patch.object(batch_runner, "CFG", {"email_registration": {}, "registration": {"driver": "protocol"}}),
        patch.object(batch_runner, "select_registration_proxy_pool", side_effect=lambda values, _: list(values)),
        patch.object(batch_runner, "refresh_proxy_sid", side_effect=lambda p: p),
        patch.object(batch_runner, "_cached_exit_ip", side_effect=lambda p: exit_ip_map.get(str(p or ""), "")),
        patch.object(batch_runner, "ProxyHealthTracker") as health_tracker,
        patch.object(batch_runner, "RegistrationRetryGuard", _NoopGuard),
        patch.object(batch_runner, "get_account_records", return_value={}),
        patch.object(batch_runner, "get_registration_checkpoints", return_value={}),
    ):
        results = batch_runner.run_batch_impl(
            count=2,
            proxy_pool=pool,
            mailboxes=mailboxes,
            workers=1,
            max_attempts=1,
            retry_delay_seconds=0,
            run_email_func=run_email,
            registration_driver="protocol",
        )

    assert len(results) == 2
    assert seen_proxies == [pool[0], pool[2]]
    assert seen_generations == [0, 1]
    # ProxyHealthTracker is only called for the succeeding account, never polluted by mailbox_side_no_code.
    assert health_tracker.return_value.record.call_count == 1
    assert health_tracker.return_value.record.call_args.kwargs["ok"] is True


def test_registration_network_preflight_runs_three_edge_checks_concurrently_and_caches_cf_country():
    import threading
    from sms_tool.registration import preflight as rp

    rp.clear_preflight_cache()
    barrier = threading.Barrier(3, timeout=3.0)

    class FakeSession:
        def __init__(self):
            self.proxies = {}

        def close(self):
            pass

    def fake_req(_session, _method, _url, **_kwargs):
        barrier.wait()
        return SimpleNamespace(status_code=200, text="", headers={"CF-IPCountry": "US"})

    proxy = "http://user_sid111111-country-us:pw@proxyus.example:2000"
    with (
        patch.object(rp, "_transport_session", lambda: FakeSession()),
        patch.object(rp, "request_with_retry", side_effect=fake_req),
        patch.object(rp, "auth_fingerprint_capabilities", lambda: {"missing": []}),
        patch.object(rp, "curl_cffi_capabilities", lambda: {"version_ok": True}),
    ):
        verdict = rp.registration_network_preflight(proxy, proxy_attempts=1, use_cache=True)

    assert verdict["ok"] is True
    assert verdict["country_code"] == "US"
    cached = rp.fresh_preflight_verdict(proxy)
    assert cached is not None
    assert cached["ok"] is True
    assert cached["country_code"] == "US"
    assert rp.fresh_preflight_verdict("http://user_sid222222-country-us:pw@proxyus.example:2000") is None
    rp.clear_preflight_cache()


def test_static_registration_pool_skips_duplicate_geo_scheme_probes_when_openai_preflight_is_fresh():
    from sms_tool.registration import batch_runner, preflight as rp

    rp.clear_preflight_cache()
    proxies = [
        "http://user_sidaaaaaa-country-us:pw@proxyus.example:2000",
        "http://user_sidbbbbbb-country-us:pw@proxyus.example:2000",
        "http://user_sidcccccc-country-us:pw@proxyus.example:2000",
    ]
    with rp._PREFLIGHT_CACHE_LOCK:
        for candidate in proxies:
            store_key = (
                rp._preflight_cache_proxy_key(candidate),
                "https://chatgpt.com",
                "https://auth.openai.com",
                "browser",
            )
            rp._PREFLIGHT_CACHE[store_key] = (
                rp.time.monotonic() + 120.0,
                {"ok": True, "profile": "firefox144", "country_code": "US"},
            )

    try:
        with (
            patch.object(batch_runner, "ProxyHealthTracker") as tracker_cls,
            patch.object(
                batch_runner,
                "_cached_exit_ip",
                return_value="",
            ),
            patch("sms_tool.phone.phone_proxy._probe_proxy_live") as live_probe,
        ):
            tracker = tracker_cls.return_value
            tracker.rank.side_effect = lambda items: list(items)
            selected = batch_runner._select_static_registration_pool(proxies)

        assert list(selected) == proxies
        assert selected.actual_countries == {p: "US" for p in proxies}
        assert live_probe.call_count == 0
    finally:
        rp.clear_preflight_cache()


def test_static_registration_pool_measures_geo_when_the_reused_preflight_verdict_has_no_country(tmp_path):
    """2026-12-20 scan P1-1: a reused verdict without ``cf-ipcountry`` measured nothing.

    Every attempt in the 12-12..12-19 batches audited ``egress_country_consistency``
    as ``unknown``: the reuse shortcut returned ``country_code=""`` instead of
    falling through to the geo probe, so ``actual_country`` (and the exit IP used
    by the interleave) stayed empty for the whole batch.
    """
    from sms_tool.phone import phone_proxy
    from sms_tool.registration import batch_runner, preflight as rp

    rp.clear_preflight_cache()
    proxies = [
        "http://user_sidaaaaaa-country-us:pw@proxyus.example:2000",
        "http://user_sidbbbbbb-country-us:pw@proxyus.example:2000",
    ]
    store_key = (rp._gateway_cache_key(proxies[0]), "https://chatgpt.com", "https://auth.openai.com", "browser")
    with rp._PREFLIGHT_CACHE_LOCK:
        rp._PREFLIGHT_CACHE[store_key] = (
            rp.time.monotonic() + 120.0,
            {"ok": True, "profile": "firefox144"},
        )

    def fake_live(candidate, expected_country=""):
        return {"ok": True, "ip": "198.51.100.9", "country_code": "US", "country": "US"}

    try:
        with (
            patch.object(batch_runner, "ProxyHealthTracker") as tracker_cls,
            patch.object(phone_proxy, "_cache_path", return_value=tmp_path / "probe.json"),
            patch.object(phone_proxy, "_TRANSIENT_CACHE", {}),
            patch.object(phone_proxy, "_probe_proxy_live", side_effect=fake_live) as live_probe,
        ):
            tracker = tracker_cls.return_value
            tracker.rank.side_effect = lambda items: list(items)
            selected = batch_runner._select_static_registration_pool(proxies)

        assert selected.actual_countries == {p: "US" for p in proxies}
        assert live_probe.call_count >= 1
    finally:
        rp.clear_preflight_cache()


def test_phone_proxy_rotates_dead_sticky_sid_without_cross_session_cache_reuse(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from sms_tool.phone import phone_proxy

    cache_file = tmp_path / "phone_proxy_probe_cache.json"
    proxies = [f"http://user_sid{i:06d}-country-us:pw@proxyus.example:2000" for i in range(4)]
    barrier = threading.Barrier(4, timeout=3.0)
    calls: list[str] = []
    lock = threading.Lock()

    def flaky_live(candidate: str, expected_country: str = "") -> dict:
        with lock:
            calls.append(candidate)
            attempt_no = len(calls)
        if attempt_no == 1:
            raise RuntimeError("curl: (28) Operation timed out")
        return {"ok": True, "ip": "198.51.100.7", "country_code": expected_country or "US", "country": "US"}

    with (
        patch.object(phone_proxy, "_cache_path", return_value=cache_file),
        patch.object(phone_proxy, "_TRANSIENT_CACHE", {}),
        patch.object(phone_proxy, "_probe_proxy_live", side_effect=flaky_live),
    ):

        def worker(p: str) -> dict:
            barrier.wait()
            return phone_proxy.probe_proxy_with_scheme_detection(p, "US", use_cache=True)

        with ThreadPoolExecutor(max_workers=4) as pool:
            outcomes = list(pool.map(worker, proxies))

    assert all(item["ok"] for item in outcomes)
    assert all(item["proxy"].startswith("http://") for item in outcomes)
    # Each sticky SID is probed independently; only the first failed session
    # rotates once.  A gateway-level cache would incorrectly collapse this to
    # two calls and reuse one session's exit for all followers.
    assert len(calls) == 5
    assert all(c.startswith("http://") for c in calls)
