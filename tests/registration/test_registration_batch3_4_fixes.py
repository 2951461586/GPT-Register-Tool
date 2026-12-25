"""Regression tests for Batch 3/4 waste removal, session lifecycle and browser polling."""

from __future__ import annotations

import contextlib
import inspect
import json
import sqlite3
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sms_tool.registration import account_stages, retry_guard as retry_guard_mod, resume as resume_mod, warmup
from sms_tool.registration import sentinel_tokens, stage_runner
from sms_tool.registration.checkpoint import SESSION_PENDING_STATE
from sms_tool.registration.state import RegistrationState, RegistrationStateMachine
from sms_tool.registration_drivers.browser_flow import session as session_mod
from sms_tool.registration_drivers.browser_session import PlaywrightBrowserSession


# --- Batch 3: StageIO opt-in -------------------------------------------------


def test_stage_runner_skips_stage_io_snapshots_by_default():
    runtime = SimpleNamespace(username="u@example.test")
    runner = stage_runner.RegistrationStageRunner(runtime, RegistrationStateMachine(lambda *_: None), runtime=runtime)
    assert runner.run_stage(RegistrationState.USER_REGISTER, lambda: "ok") == "ok"
    assert runner.last_stage_io is None


# --- Batch 3: retry_guard locks, init memo, prune throttle --------------------


def test_sqlite_retry_guard_check_uses_no_cross_process_lock_and_memoizes_init(tmp_path):
    db = tmp_path / "guard.sqlite3"
    guard = retry_guard_mod.RegistrationRetryGuard({}, path=db)
    guard.mark_dead_end("a@example.test", reason="user_already_exists")  # warms DB + schema init
    with patch.object(guard, "_init_sqlite_conn", wraps=guard._init_sqlite_conn) as init:
        guard.check("a@example.test")
        guard.check("missing@example.test")
        guard.record("b@example.test", failure_class="network", error="connection reset")
    # Already initialized in this process: later connections skip schema/meta init.
    assert init.call_count == 0

    # Fresh DB connection reads must not need the cross-process write lock.
    fresh_guard = retry_guard_mod.RegistrationRetryGuard({}, path=tmp_path / "other.sqlite3")
    fresh_guard.mark_dead_end("a@example.test", reason="user_already_exists")
    with patch.object(
        retry_guard_mod,
        "cross_process_write_lock",
        side_effect=AssertionError("SQLite read must not take cross-process write lock"),
    ):
        assert fresh_guard.check("a@example.test")["deferred"] is True
        assert fresh_guard.check("missing@example.test")["deferred"] is False


def test_sqlite_retry_guard_prune_is_throttled_per_path(tmp_path):
    db = tmp_path / "guard.sqlite3"
    guard = retry_guard_mod.RegistrationRetryGuard({}, path=db)
    guard.record("fresh@example.test", failure_class="network", error="connection reset")
    with contextlib.closing(sqlite3.connect(str(db))) as conn, conn:
        conn.execute(
            "INSERT INTO registration_retry_guard (email, consecutive, last_attempt_at, cooldown_until, dead_end) "
            "VALUES ('stale@example.test', 1, ?, 0, 0)",
            (int(time.time()) - retry_guard_mod._STALE_EXPIRED_TTL_SECONDS - 100,),
        )
    # Second write inside the same prune window must not run the stale DELETE scans.
    guard.record("other@example.test", failure_class="network", error="connection reset")
    assert "stale@example.test" in guard._read()
    retry_guard_mod._SQLITE_LAST_PRUNE_AT.pop(str(db.resolve()), None)
    guard.record("other@example.test", failure_class="network", error="connection reset")
    assert "stale@example.test" not in guard._read()


# --- Batch 3: checkpoint I/O -------------------------------------------------


def test_resume_does_not_reload_checkpoint_already_loaded_by_bootstrap():
    wf: Any = SimpleNamespace(
        runtime=SimpleNamespace(
            mailbox=SimpleNamespace(email="a@example.test"), resume_checkpoint={}, resume_checkpoint_loaded=True
        ),
        input_mailbox=object(),
        persistence=object(),
        config={},
    )
    with patch.object(
        resume_mod.registration_checkpoint,
        "load_resumable_checkpoint",
        side_effect=AssertionError("checkpoint already loaded by bootstrap"),
    ):
        assert resume_mod.resume_post_create(wf) is None


def test_persist_checkpoint_only_upserts_account_on_session_introducing_states():
    upserts = []

    class _Persistence:
        def save_checkpoint(self, *a, **kw):
            pass

        def upsert_account(self, *a, **kw):
            upserts.append((a, kw))

    s = SimpleNamespace(username="a@example.test", access_token="tok")
    wf: Any = SimpleNamespace(runtime=s, persistence=_Persistence(), config={})
    with patch.object(resume_mod, "checkpoint_payload", return_value={"access_token": "tok"}):
        resume_mod.persist_checkpoint(wf, "at_probe_complete")
        assert upserts == []
        resume_mod.persist_checkpoint(wf, SESSION_PENDING_STATE)
        assert len(upserts) == 1


# --- Batch 3: session close on failure / adoption ----------------------------


class _ClosableSession:
    def __init__(self):
        self.closed = False
        self.cookies = MagicMock()
        self.proxies = {}

    def close(self):
        self.closed = True

    def post(self, *_a, **_kw):
        resp = MagicMock()
        resp.json.return_value = {"token": "t", "p": "p", "so": "s"}
        return resp

    def get(self, *_a, **_kw):
        return MagicMock(status_code=200)


def test_extract_sentinel_http_closes_session_even_on_missing_authorize():
    made = []

    class _Missing(_ClosableSession):
        def __init__(self):
            super().__init__()
            made.append(self)

        def post(self, _url, *, data, **kw):
            resp = super().post(_url, data=data, **kw)
            body = json.loads(data)
            if body["flow"] == "authorize_continue":
                resp.json.return_value = {"token": "", "so": ""}
            return resp

    with patch.object(sentinel_tokens.curl_requests, "Session", _Missing):
        assert sentinel_tokens.extract_sentinel_http(persist=False, device_id="did-1") is None
    assert made and made[0].closed is True


@pytest.mark.parametrize("ok", [False, True])
def test_recover_created_account_session_closes_only_unadopted_login_session(ok):
    login_session = _ClosableSession()
    session = _ClosableSession()
    s = SimpleNamespace(
        access_token="",
        existing_account=False,
        create_ok=True,
        session=session,
        create_data={},
        mailbox=SimpleNamespace(email="a@example.test"),
        username="a@example.test",
        proxy="",
        device_id="did",
        chat_base="https://chatgpt.example",
        auth_base="https://auth.example",
        csrf_token="csrf",
        base_headers={},
        session_logging_id="sid",
        sentinel_token="st",
        sentinel_so_token="so",
        login_session=None,
        existing_login_error="",
    )
    r = SimpleNamespace(
        _create_account_continue_url=lambda _d: "",
        _set_oai_did_cookie=lambda *_a: None,
        _login_existing_account_with_email_otp=lambda **_kw: {"ok": ok, "error": "bad_credentials"},
        _stored_registration_totp=lambda _u: "",
        _fetch_auth_session=lambda *_a, **_kw: {"body": {"ok": 1}},
        _auth_session_access_token=lambda _b: "fresh-at",
        _sanitize_text=lambda x: str(x),
    )
    wf: Any = SimpleNamespace(runtime=s, r=r, _install_edge_challenge_hook=lambda _s: None, config={})
    with (
        patch.object(account_stages, "_new_registration_session", return_value=login_session),
        patch.object(account_stages.registration_checkpoint, "has_nextauth_session_cookie", return_value=False),
        patch.object(account_stages, "_login_probe_password", return_value="pw"),
    ):
        account_stages._recover_created_account_session(wf)
    if ok:
        assert login_session.closed is False
        assert s.session is login_session
    else:
        assert login_session.closed is True


# --- Batch 4: browser session polling & context deadline ---------------------


def test_in_page_session_poll_tolerates_single_transient_context_closed():
    page = MagicMock()
    page.evaluate.side_effect = [
        RuntimeError("Target page, context or browser has been closed"),
        {"status": 200, "body": {"accessToken": "new-at", "user": {"email": "a@example.test"}}},
    ]
    with patch.object(session_mod.time, "sleep"):
        out = session_mod._session_payload_in_page(page, "https://chatgpt.com", "a@example.test", timeout_seconds=5)
    assert out["access_token"] == "new-at"
    assert page.evaluate.call_count == 2


def test_fetch_session_endpoint_forwards_context_timeout_and_falls_back():
    seen = []

    class _New:
        def fetch_json(self, url, *, timeout_ms=0, context_timeout_ms=None):
            seen.append((timeout_ms, context_timeout_ms))
            return {"status": 200, "body": {}}

    session_mod._fetch_session_endpoint(_New(), "https://chatgpt.com/api/auth/session", 4000)
    assert seen == [(4000, 4000)]

    class _Mid:
        def fetch_json(self, url, *, timeout_ms=0):
            return {"url": url, "timeout_ms": timeout_ms}

    out = session_mod._fetch_session_endpoint(_Mid(), "u", 1234)
    assert out == {"url": "u", "timeout_ms": 1234}


def test_fetch_json_bounds_ensure_chatgpt_context_by_caller_budget():
    calls = []
    fake: Any = SimpleNamespace(
        page=SimpleNamespace(url="https://chatgpt.com/", evaluate=lambda *_a, **_kw: {"status": 200, "body": {}}),
        context=None,
        timeout_ms=90_000,
        select_live_page=lambda: None,
        _is_chatgpt_url=lambda _u: True,
        ensure_chatgpt_context=lambda **kw: calls.append(kw) or True,
        switch_to_chatgpt_page=lambda: False,
    )
    out = PlaywrightBrowserSession.fetch_json(
        fake, "https://chatgpt.com/api/auth/session", timeout_ms=5_000, context_timeout_ms=5_000
    )
    assert out["status"] == 200
    assert calls and calls[0]["goto_timeout_ms"] == 5_000 and calls[0]["auto_jump_wait"] <= 5


# --- Batch 4: warmup cancellable pacing and post-TOTP order ------------------


def test_warmup_default_sleep_is_cancellable_and_skips_trailing_path_sleep():
    session = SimpleNamespace(get=lambda *_a, **_kw: SimpleNamespace(status_code=200))
    rt = SimpleNamespace(
        success=True, access_token="at", session=session, chat_base="https://chatgpt.example", device_id="d"
    )
    wf: Any = SimpleNamespace(
        runtime=rt, config={"registration": {"chatgpt_bootstrap": {"enabled": True}}}, fingerprint_country="US"
    )
    calls = []

    def fake_sleep(seconds, *, poll_interval=0.0):
        calls.append(seconds)
        return False

    with patch.object(warmup, "cancellable_sleep", side_effect=fake_sleep):
        result = warmup.run_post_signup_warmup(wf, uniform_fn=lambda lo, hi: 1.0)
    # Default dwell range for unset config is 0 -> only N-1 pacing sleeps, no trailing sleep.
    assert len(calls) == len(warmup.WARMUP_PATHS) - 1
    assert result["dwell_seconds"] == 0.0 and result["ok"] is True

    cancel_calls = []

    def cancelling_sleep(seconds, *, poll_interval=0.0):
        cancel_calls.append(seconds)
        return len(cancel_calls) >= 2

    with patch.object(warmup, "cancellable_sleep", side_effect=cancelling_sleep):
        partial = warmup.run_post_signup_warmup(wf, uniform_fn=lambda lo, hi: 1.0)
    assert len(cancel_calls) == 2  # cancelled during walk: dwell skipped
    assert partial["dwell_seconds"] == 0.0 and len(partial["statuses"]) == 2


def test_warmup_runs_after_totp_in_protocol_and_resume_paths():
    from sms_tool.registration.handlers import RegistrationEmailWorkflow
    from sms_tool.registration.state import PROTOCOL_PIPELINE

    methods = [step.method for step in PROTOCOL_PIPELINE]
    assert methods.index("enroll_totp") < methods.index("post_signup_warmup") < methods.index("finalize")
    # Both entry paths execute the single shared pipeline table, not hand-copied tails.
    assert "run_protocol_pipeline(self)" in inspect.getsource(RegistrationEmailWorkflow.run)
    assert "run_protocol_pipeline(workflow, resume=True" in inspect.getsource(resume_mod.resume_post_create)
