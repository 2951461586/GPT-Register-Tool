import json
from argparse import Namespace
from types import SimpleNamespace

from sms_tool.accounts.account_password_set import (
    PasswordSetRequest,
    _add_password_authorize_url,
    _auth_page_of,
    _password_step_ready,
    generate_strong_password,
    set_password_batch,
)
from sms_tool.commands.password_set import run_set_password
from sms_tool.storage import init_database, list_account_records, update_account_password, upsert_account


def test_generate_strong_password_guarantees_all_character_classes():
    for _ in range(20):
        value = generate_strong_password()
        assert len(value) == 18
        assert any(ch.islower() for ch in value)
        assert any(ch.isupper() for ch in value)
        assert any(ch.isdigit() for ch in value)
        assert "#" in value


def test_auth_page_is_read_from_the_continue_url_query():
    url = "https://auth.openai.com/log-in/password?auth_page=tx-123&x=1"
    assert _auth_page_of(url) == "tx-123"
    assert _auth_page_of("https://auth.openai.com/email-verification") == ""


def test_password_step_ready_accepts_the_reset_password_page_only():
    assert _password_step_ready({"page": {"type": "reset_password_new_password"}})
    assert not _password_step_ready({"page": {"type": "external_url"}})
    assert not _password_step_ready({"page": {"type": "mfa_challenge"}})


def test_add_password_authorize_url_carries_the_add_password_switch():
    ctx = SimpleNamespace(
        auth_base="https://auth.openai.com",
        chat_base="https://chatgpt.com",
        did="device-1",
    )
    transport = SimpleNamespace(endpoints=SimpleNamespace(API_BASE="https://api.openai.com"))
    url = _add_password_authorize_url(ctx, "user@example.com", transport)
    assert "post_login_add_password=true" in url
    assert "login_hint=user%40example.com" in url
    assert "reauth=password" in url
    assert "code_challenge_method=S256" in url


def test_batch_skips_accounts_with_a_stored_password_unless_forced(monkeypatch):
    accounts = [
        {"email": "a@example.com", "password": ""},
        {"email": "b@example.com", "password": "already-set"},
    ]
    seen = []

    def worker(account, request):
        seen.append(account["email"])
        return {"ok": True, "mode": "add"}

    result = set_password_batch(accounts, PasswordSetRequest(workers=2), worker=worker)
    assert result["ok"]
    assert result["success"] == 1
    assert result["skipped"] == 1
    assert seen == ["a@example.com"]
    assert [item["email"] for item in result["results"]] == ["a@example.com", "b@example.com"]
    assert result["results"][1]["skipped"] is True


def test_batch_does_not_skip_passwordless_accounts_with_a_local_password():
    accounts = [{"email": "p@example.com", "password": "local-only", "registration_mode": "passwordless"}]
    seen = []

    def worker(account, request):
        seen.append(account["email"])
        return {"ok": True, "mode": "add"}

    result = set_password_batch(accounts, PasswordSetRequest(workers=1), worker=worker)
    assert result["ok"] and result["success"] == 1 and result["skipped"] == 0
    assert seen == ["p@example.com"]


def test_batch_force_runs_existing_password_accounts():
    accounts = [{"email": "b@example.com", "password": "already-set"}]
    seen = []

    def worker(account, request):
        seen.append(account["email"])
        return {"ok": True, "mode": "reset"}

    result = set_password_batch(
        accounts,
        PasswordSetRequest(workers=1, force=True),
        worker=worker,
    )
    assert result["ok"] and result["success"] == 1 and result["failed"] == 0
    assert seen == ["b@example.com"]


def test_batch_records_worker_failure_without_losing_order():
    def worker(account, request):
        if account["email"] == "a@example.com":
            return {"ok": False, "stage": "otp", "error": "otp_timeout"}
        return {"ok": True, "mode": "add"}

    result = set_password_batch(
        [{"email": "a@example.com"}, {"email": "b@example.com"}],
        PasswordSetRequest(workers=2),
        worker=worker,
    )
    assert not result["ok"]
    assert result["success"] == 1 and result["failed"] == 1
    assert [item["email"] for item in result["results"]] == ["a@example.com", "b@example.com"]


def test_update_account_password_updates_row_and_session_json(tmp_path):
    db = tmp_path / "accounts.sqlite3"
    session = tmp_path / "session_user.json"
    session.write_text(
        json.dumps({"email": "user@example.com", "access_token": "at"}),
        encoding="utf-8",
    )
    cfg = {"chatgpt": {}, "storage": {"sqlite_path": str(db)}}
    init_database(runtime_config=cfg)
    upsert_account(
        {
            "email": "user@example.com",
            "success": True,
            "status": "registered",
            "access_token": "at",
            "json_path": str(session),
            "mailbox": {"email": "user@example.com", "provider": "graph"},
        },
        runtime_config=cfg,
    )
    assert update_account_password("user@example.com", "NewPass123#", runtime_config=cfg)
    rows = list_account_records(runtime_config=cfg)
    assert rows[0]["password"] == "NewPass123#"
    assert json.loads(session.read_text(encoding="utf-8"))["password"] == "NewPass123#"
    assert not update_account_password("missing@example.com", "x", runtime_config=cfg)


def test_cli_adapter_maps_arguments_to_request_and_requires_accounts():
    emitted = []
    captured = []

    def request_type(**kwargs):
        captured.append(kwargs)
        return PasswordSetRequest(**kwargs)

    def batch(accounts, request):
        captured.append(([item["email"] for item in accounts], request.workers))
        return {"ok": True, "total": 1, "success": 1, "failed": 0, "skipped": 0, "results": []}

    args = Namespace(
        set_password_workers=5,
        workers=2,
        set_password_force=True,
        set_password_timeout=120,
        set_password_otp_timeout=240,
        proxy="http://example:8080",
        email="user@example.com",
        email_file=None,
        desktop_ipc=False,
    )
    run_set_password(
        args,
        load_accounts=lambda emails: [{"email": emails[0]}],
        password_batch=batch,
        request_type=request_type,
        emit_result=lambda payload, enabled=False: emitted.append(payload),
    )
    assert emitted and emitted[0]["ok"]
    assert captured[0] == {
        "workers": 5,
        "force": True,
        "timeout": 120,
        "otp_timeout": 240,
        "proxy": "http://example:8080",
    }
    assert captured[1] == (["user@example.com"], 5)
