"""Offline coverage for the password-set protocol helpers and both routes (path A/B)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sms_tool.accounts import password_set as ps
from sms_tool.accounts.password_set import PasswordSetRequest


def _response(status=200, *, body=None, url="", next_url="", headers=None):
    return SimpleNamespace(
        status_code=status,
        body=body if body is not None else {},
        url=url,
        next_url=next_url,
        headers=headers or {},
    )


def _api(responses, *, validate=(True, {"page": {"type": "reset_password_new_password"}}), otp="123456"):
    queue = list(responses)

    def request_with_retry(session, method, url, **kwargs):
        if not queue:
            raise AssertionError(f"unexpected request: {method} {url}")
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return SimpleNamespace(
        request_with_retry=request_with_retry,
        _json_or_raw=lambda response, limit=300: dict(getattr(response, "body", {}) or {}),
        _response_next_url=lambda response, base: str(getattr(response, "next_url", "") or ""),
        _auth_request_headers=lambda base, **kwargs: {**base, "X-Did": kwargs.get("did", "")},
        auth_impersonate=lambda: "chrome146",
        _validate_email_otp=lambda *args, **kwargs: validate,
        _is_mfa_challenge_payload=lambda payload: False,
        _complete_existing_login_totp=lambda *args, **kwargs: {"ok": False},
        poll_email_otp=lambda *args, **kwargs: otp,
        current_config_data=lambda: {},
        openai_auth_headers=lambda *args, **kwargs: {"User-Agent": "ua"},
    )


def _ctx():
    return SimpleNamespace(
        session=SimpleNamespace(close=lambda: None),
        did="did-1",
        logging_id="log-1",
        base_headers={"User-Agent": "ua"},
        auth_base="https://auth.openai.com",
        chat_base="https://chatgpt.com",
        proxy="",
        referer="",
        transport=SimpleNamespace(endpoints=SimpleNamespace(API_BASE="https://api.openai.com")),
    )


def _account():
    return {"email": "user@example.com", "totp_secret": ""}


# ── small helpers ────────────────────────────────────────────────────────────


def test_account_data_merges_raw_json_session_file_and_columns(tmp_path):
    session_path = tmp_path / "session.json"
    session_path.write_text(json.dumps({"email": "Session@Example.com", "access_token": "at"}), encoding="utf-8")
    record = {
        "email": "User@Example.com",
        "raw_json": json.dumps({"mailbox": {"provider": "remail"}, "password_unknown": True}),
        "json_path": str(session_path),
        "mailbox_token": "svc-token",
        "purchase_id": "order-1",
        "device_id": "",
    }
    data = ps._account_data(record)
    assert data["email"] == "user@example.com"
    assert data["password_unknown"] is True
    assert data["access_token"] == "at"
    assert data["mailbox"]["provider"] == "remail"
    assert data["mailbox"]["token"] == "svc-token"
    assert data["mailbox"]["purchase_id"] == "order-1"


def test_account_data_tolerates_malformed_blobs_and_missing_session(tmp_path):
    data = ps._account_data({"email": "x@example.com", "raw_json": "{bad", "json_path": str(tmp_path / "missing.json")})
    assert data["email"] == "x@example.com"
    assert ps._account_data({"raw_json": "[]"}) == {"mailbox": {}} or "mailbox" not in ps._account_data(
        {"raw_json": "[]"}
    )
    assert ps._account_data({}) == {}


def test_safe_error_redacts_proxy_credentials_and_truncates():
    assert ps._safe_error("failed https://user:pass@host:1234/path") == "failed https://[REDACTED]@host:1234/path"
    assert len(ps._safe_error("x" * 500)) == 300
    assert ps._safe_error(None) == ""


def test_page_type_and_password_step_ready_variants():
    assert ps._page_type({"page": {"type": " MFA_CHALLENGE "}}) == "mfa_challenge"
    assert ps._page_type({"page_type": "External_URL"}) == "external_url"
    assert ps._page_type(None) == ""
    assert ps._password_step_ready({"page": {"type": ""}})
    assert ps._password_step_ready({"page_type": "reset_password_new_password"})
    assert not ps._password_step_ready({"page": {"type": "mfa_challenge"}})


def test_passwordless_registration_modes():
    assert ps._passwordless_registration({"registration_mode": "passwordless"})
    assert ps._passwordless_registration({"registration_mode": "passwordless-signup"})
    assert ps._passwordless_registration({"registration_mode": "login_or_signup"})
    assert ps._passwordless_registration({"registration_mode": "har"})
    assert ps._passwordless_registration({"password_unknown": True})
    assert not ps._passwordless_registration({"registration_mode": "email_password", "password_unknown": False})


def test_bases_falls_back_to_endpoint_constants():
    api = _api([])
    api.current_config_data = lambda: {"chatgpt": {"auth_base_url": "https://auth.example/", "chat_base_url": ""}}
    transport = SimpleNamespace(
        endpoints=SimpleNamespace(AUTH_BASE="https://default-auth", CHATGPT_BASE="https://default-chat")
    )
    auth_base, chat_base = ps._bases(api, transport)
    assert auth_base == "https://auth.example"
    assert chat_base == "https://default-chat"


def test_headers_poll_code_and_validate_otp_delegate(monkeypatch):
    api = _api([])
    seen = {}

    def poll_email_otp(mailbox, **kwargs):
        seen["poll"] = kwargs
        return " 654321 "

    api.poll_email_otp = poll_email_otp
    monkeypatch.setattr(ps, "_issue_sentinel", lambda *args, **kwargs: ("tok", "so"))
    ctx = _ctx()
    headers = ps._headers(ctx, api, "https://ref", ("t", "s"), {"X": "1"})
    assert headers["X-Did"] == "did-1"

    mailbox = object()
    request = PasswordSetRequest(otp_timeout=10)
    assert ps._poll_code(api, mailbox, request, None, 123) == "654321"
    assert seen["poll"]["timeout"] == 30
    assert seen["poll"]["issued_after_unix"] == 123

    ok, data, sentinel = ps._validate_otp(ctx, api, "654321")
    assert ok is True
    assert data["page"]["type"] == "reset_password_new_password"
    assert sentinel == ("tok", "so")


def test_complete_mfa_handles_no_mfa_missing_secret_success_and_failure(monkeypatch):
    ctx = _ctx()
    api = _api([])
    api._is_mfa_challenge_payload = lambda payload: payload.get("mfa") is True
    assert ps._complete_mfa(ctx, api, {"mfa": False}, _account(), ("", "")) == {
        "ok": True,
        "data": {"mfa": False},
    }
    assert ps._complete_mfa(ctx, api, {"mfa": True}, _account(), ("", "")) == {
        "ok": False,
        "stage": "mfa",
        "error": "totp_secret_missing",
    }
    account = {"email": "user@example.com", "totp_secret": "SECRET"}
    api._complete_existing_login_totp = lambda *a, **k: {"ok": False, "error": "bad_totp"}
    assert ps._complete_mfa(ctx, api, {"mfa": True}, account, ("t", "s")) == {
        "ok": False,
        "stage": "mfa",
        "error": "bad_totp",
    }
    api._complete_existing_login_totp = lambda *a, **k: {
        "ok": True,
        "data": {"page": {"type": "reset_password_new_password"}},
    }
    result = ps._complete_mfa(ctx, api, {"mfa": True}, account, ("t", "s"))
    assert result["ok"] and result["data"]["page"]["type"] == "reset_password_new_password"


def test_submit_password_success_and_failure(monkeypatch):
    monkeypatch.setattr(ps, "_issue_sentinel", lambda *args, **kwargs: ("tok", "so"))
    ctx = _ctx()
    api = _api([_response(200)])
    assert ps._submit_password(ctx, api, "reset", "pw") == {"ok": True}

    api = _api([_response(500, body={"error": "boom"})])
    result = ps._submit_password(ctx, api, "add", "pw")
    assert result["ok"] is False
    assert result["stage"] == "password_set"
    assert "password_set_failed:500" in result["error"]


def test_finish_with_otp_branches(monkeypatch):
    monkeypatch.setattr(ps, "_issue_sentinel", lambda *args, **kwargs: ("tok", "so"))
    ctx = _ctx()
    account = _account()
    request = PasswordSetRequest()
    mailbox = object()

    api = _api([], otp="")
    assert ps._finish_with_otp(ctx, api, account, mailbox, request, None, "reset", "pw", 0) == {
        "ok": False,
        "stage": "otp",
        "error": "otp_timeout",
    }

    api = _api([], validate=(False, {"error": "bad"}))
    result = ps._finish_with_otp(ctx, api, account, mailbox, request, None, "reset", "pw", 0)
    assert result["stage"] == "otp_validate"

    api = _api([], validate=(True, {"mfa": True}))
    api._is_mfa_challenge_payload = lambda payload: bool(payload.get("mfa"))
    result = ps._finish_with_otp(ctx, api, account, mailbox, request, None, "reset", "pw", 0)
    assert result["stage"] == "mfa"

    api = _api([], validate=(True, {"page": {"type": "external_url"}}))
    result = ps._finish_with_otp(ctx, api, account, mailbox, request, None, "reset", "pw", 0)
    assert result["stage"] == "password_step"
    assert "external_url" in result["error"]

    api = _api([_response(200)])
    assert ps._finish_with_otp(ctx, api, account, mailbox, request, None, "add", "pw", 0) == {"ok": True}


# ── reset path (A) ───────────────────────────────────────────────────────────


def test_reset_path_rejects_authorize_failure_and_missing_auth_page(monkeypatch):
    monkeypatch.setattr(ps, "_issue_sentinel", lambda *args, **kwargs: ("tok", "so"))
    ctx = _ctx()
    account = _account()
    request = PasswordSetRequest()

    api = _api([_response(401)])
    result = ps._run_reset_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "stage": "authorize", "error": "authorize_continue_failed:401"}

    api = _api([_response(200, body={})])
    result = ps._run_reset_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "stage": "authorize", "error": "auth_page_missing"}


def test_reset_path_reports_page_failure_and_send_otp_statuses(monkeypatch):
    monkeypatch.setattr(ps, "_issue_sentinel", lambda *args, **kwargs: ("tok", "so"))
    ctx = _ctx()
    account = _account()
    request = PasswordSetRequest()

    api = _api([_response(200, next_url="https://auth.openai.com/log-in/password?auth_page=tx-1"), _response(500)])
    result = ps._run_reset_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "stage": "password_page", "error": "password_page_failed:500"}

    api = _api(
        [
            _response(200, next_url="https://auth.openai.com/log-in/password?auth_page=tx-1"),
            _response(200),
            _response(400),
        ]
    )
    result = ps._run_reset_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "route": "add", "error": "password_send_otp_400"}

    api = _api(
        [
            _response(200, next_url="https://auth.openai.com/log-in/password?auth_page=tx-1"),
            _response(200),
            _response(503),
        ]
    )
    result = ps._run_reset_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "stage": "send_otp", "error": "password_send_otp_failed:503"}


def test_reset_path_success_uses_body_continue_url_and_validates(monkeypatch):
    monkeypatch.setattr(ps, "_issue_sentinel", lambda *args, **kwargs: ("tok", "so"))
    ctx = _ctx()
    api = _api(
        [
            _response(200, body={"continue_url": "https://auth.openai.com/log-in/password?auth_page=body-tx"}),
            _response(200),
            _response(200),
            _response(200),
        ],
        otp="123456",
    )
    result = ps._run_reset_path(ctx, api, _account(), object(), PasswordSetRequest(), None, "pw")
    assert result == {"ok": True}
    assert ctx.referer.endswith("auth_page=body-tx")


# ── add path (B) ─────────────────────────────────────────────────────────────


def test_add_path_branches(monkeypatch):
    monkeypatch.setattr(ps, "_issue_sentinel", lambda *args, **kwargs: ("tok", "so"))
    ctx = _ctx()
    account = _account()
    request = PasswordSetRequest()

    api = _api([_response(500, url="https://chatgpt.com/")])
    result = ps._run_add_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "stage": "authorize", "error": "add_password_authorize_failed:500"}

    api = _api([_response(200, url="https://auth.openai.com/email-verification?auth_page=tx-1"), _response(500)])
    result = ps._run_add_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "stage": "email_verification_page", "error": "email_verification_page_failed:500"}

    api = _api([_response(200, url="https://auth.openai.com/email-verification"), _response(503)])
    result = ps._run_add_path(ctx, api, account, object(), request, None, "pw")
    assert result == {"ok": False, "stage": "send_otp", "error": "add_password_otp_send_failed:503"}

    api = _api(
        [
            _response(200, url="https://auth.openai.com/email-verification?auth_page=tx-1"),
            _response(200),
            _response(200),
            _response(200),
            _response(200),
        ],
        otp="654321",
    )
    assert ps._run_add_path(ctx, api, account, object(), request, None, "pw") == {"ok": True}
    assert ctx.referer.endswith("auth_page=tx-1")


# ── mailbox + orchestration ──────────────────────────────────────────────────


def test_mailbox_for_uses_saved_mailbox_then_pool_then_none(monkeypatch):
    from sms_tool.codex import oauth as codex_oauth
    from sms_tool.mailbox import router as mailbox_router

    monkeypatch.setattr(codex_oauth, "_mailbox_from_data", lambda data: "saved-mailbox")
    assert ps._mailbox_for({"email": "a@example.com"}) == "saved-mailbox"

    monkeypatch.setattr(codex_oauth, "_mailbox_from_data", lambda data: None)
    monkeypatch.setattr(mailbox_router, "load_mailbox_pool", lambda: [SimpleNamespace(email="A@example.com")])
    found = ps._mailbox_for({"email": "a@example.com"})
    assert found.email == "A@example.com"
    assert ps._mailbox_for({"email": ""}) is None

    def _boom():
        raise OSError("pool unavailable")

    monkeypatch.setattr(mailbox_router, "load_mailbox_pool", _boom)
    assert ps._mailbox_for({"email": "missing@example.com"}) is None


def test_load_password_set_accounts_filters_and_skips_blank_rows(monkeypatch):
    api = SimpleNamespace(
        list_account_records=lambda: [
            {"email": "", "raw_json": "{}"},
            {"email": "a@example.com", "raw_json": "{}"},
            {"email": "b@example.com", "raw_json": "{}"},
        ]
    )
    monkeypatch.setattr(ps, "_store_api", lambda: api)
    assert [item["email"] for item in ps.load_password_set_accounts()] == ["a@example.com", "b@example.com"]
    assert [item["email"] for item in ps.load_password_set_accounts(["B@example.com", " "])] == ["b@example.com"]


def test_set_account_password_one_missing_email_and_mailbox(monkeypatch):
    assert ps.set_account_password_one({"email": ""}, PasswordSetRequest()) == {
        "ok": False,
        "email": "",
        "error": "missing_email",
    }
    monkeypatch.setattr(ps, "_mailbox_for", lambda account: None)
    assert ps.set_account_password_one({"email": "a@example.com"}, PasswordSetRequest()) == {
        "ok": False,
        "email": "a@example.com",
        "stage": "mailbox",
        "error": "missing_mailbox",
    }


def test_set_account_password_one_success_reset_add_fallback_and_failures(monkeypatch):
    monkeypatch.setattr(ps, "_mailbox_for", lambda account: object())
    store = SimpleNamespace(
        update_account_password=lambda email, pw: True,
        emit=lambda *a, **k: None,
    )
    monkeypatch.setattr(ps, "_store_api", lambda: store)
    monkeypatch.setattr(ps, "_auth_api", lambda: SimpleNamespace(current_config_data=lambda: {}))
    monkeypatch.setattr(
        ps, "_transport_api", lambda: SimpleNamespace(endpoints=SimpleNamespace(API_BASE="https://api"))
    )
    monkeypatch.setattr(ps, "resolve_account_proxy", lambda account, **kw: "proxy")
    monkeypatch.setattr(ps, "_open_context", lambda *a, **k: _ctx())
    monkeypatch.setattr(ps, "_close_context", lambda ctx: None)

    calls: list[str] = []

    def reset_ok(*args, **kwargs):
        calls.append("reset")
        return {"ok": True}

    monkeypatch.setattr(ps, "_run_reset_path", reset_ok)
    result = ps.set_account_password_one({"email": "A@Example.com"}, PasswordSetRequest(), password="pw-123")
    assert result == {"ok": True, "email": "a@example.com", "mode": "reset"}
    assert calls == ["reset"]

    def reset_to_add(*args, **kwargs):
        calls.append("reset")
        return {"ok": False, "route": "add", "error": "password_send_otp_400"}

    def add_ok(*args, **kwargs):
        calls.append("add")
        return {"ok": True}

    monkeypatch.setattr(ps, "_run_reset_path", reset_to_add)
    monkeypatch.setattr(ps, "_run_add_path", add_ok)
    result = ps.set_account_password_one({"email": "a@example.com"}, PasswordSetRequest())
    assert result == {"ok": True, "email": "a@example.com", "mode": "add"}
    assert calls[-2:] == ["reset", "add"]

    monkeypatch.setattr(ps, "_run_add_path", lambda *a, **k: {"ok": False, "stage": "otp", "error": "otp_timeout"})
    result = ps.set_account_password_one({"email": "a@example.com"}, PasswordSetRequest())
    assert result == {
        "ok": False,
        "email": "a@example.com",
        "mode": "add",
        "stage": "otp",
        "error": "otp_timeout",
    }

    monkeypatch.setattr(ps, "_run_reset_path", reset_ok)
    store.update_account_password = lambda email, pw: False
    result = ps.set_account_password_one({"email": "a@example.com"}, PasswordSetRequest())
    assert result == {
        "ok": False,
        "email": "a@example.com",
        "mode": "reset",
        "stage": "storage",
        "error": "password_store_failed",
    }


def test_set_password_batch_empty_and_worker_exception(monkeypatch):
    assert ps.set_password_batch([], PasswordSetRequest()) == {
        "ok": True,
        "total": 0,
        "success": 0,
        "failed": 0,
        "skipped": 0,
        "results": [],
    }

    def worker(account, request):
        raise RuntimeError("proxy socks5://u:p@host failed")

    result = ps.set_password_batch([{"email": "a@example.com"}], PasswordSetRequest(workers=1), worker=worker)
    assert result["ok"] is False and result["failed"] == 1
    assert "[REDACTED]" in result["results"][0]["error"]


def test_open_and_close_context_wire_identity_and_tolerate_errors():
    calls: list[str] = []

    class _Session:
        cookies = SimpleNamespace(set=lambda *a, **k: calls.append("cookie"))

        def close(self):
            calls.append("close")

    transport_api = SimpleNamespace(
        auth_headers=SimpleNamespace(select_auth_fingerprint=lambda rotate=True: None),
        http_backend=SimpleNamespace(new_session=lambda proxy="": _Session()),
        tls_fingerprint=SimpleNamespace(apply_to_session=lambda session: calls.append("tls")),
        endpoints=SimpleNamespace(AUTH_BASE="https://auth", CHATGPT_BASE="https://chat"),
    )
    api = _api([])
    ctx = ps._open_context(
        {"email": "a@example.com", "device_id": "dev", "identity_context": {}}, "p", api, transport_api
    )
    assert ctx.did == "dev"
    assert ctx.base_headers["User-Agent"] == "ua"
    ps._close_context(ctx)
    assert "close" in calls
    ps._close_context(SimpleNamespace(session=object()))


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
