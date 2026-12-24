"""Offline tests for ``sms_tool.accounts.account_email_change``.

Transport, relogin, liveness and OTP polling are injected or patched -- no
network, no SQLite writes, no proxy credentials.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from sms_tool.accounts import account_email_change as ec
from sms_tool.mailbox.types import MailboxAccount


def _target(email="new@outlook.com") -> MailboxAccount:
    return MailboxAccount(email=email, provider="outlook", source="pool", token="tok", password="pw")


def test_safe_error_redacts_env_keys(monkeypatch) -> None:
    monkeypatch.setenv("REMAIL_API_KEY", "secret-remail")
    monkeypatch.setenv("SMAILR_API_KEY", "secret-smailr")
    text = ec._safe_error("failed with secret-remail and secret-smailr")
    assert "secret-" not in text and text.count("[REDACTED]") == 2
    assert ec._safe_error("") == ""


def test_account_data_cookie_and_session_id() -> None:
    record = {"email": " User@X.com ", "raw_json": json.dumps({"a": 1}), "b": 2}
    data = ec._account_data(record)
    assert data["a"] == 1 and data["b"] == 2 and data["email"] == "user@x.com"

    broken = ec._account_data({"email": "a@b.c", "raw_json": "{bad"})
    assert broken["email"] == "a@b.c"

    assert ec._cookie_header({"cookie_header": "a=1"}) == "a=1"
    assert ec._cookie_header({"session_token": "st"}) == "__Secure-next-auth.session-token=st"
    assert ec._cookie_header({"auth_session": {"sessionToken": "st2"}}) == "__Secure-next-auth.session-token=st2"
    assert ec._cookie_header({}) == ""

    sid = ec._session_id({"auth_session": {"id": "sid-1"}})
    assert sid == "sid-1"
    assert ec._session_id({})  # uuid4 fallback non-empty


def test_provider_names_and_mailbox_data() -> None:
    assert ec._provider_name("cf-worker") == "cfworker"
    assert ec._provider_name("i_cloud") == "icloud"
    assert ec._provider_name(" ReMail ") == "remail"
    mb = _target()
    data = ec._mailbox_data(mb)
    assert data["email"] == "new@outlook.com" and data["token"] == "tok"
    assert ec._matches_persistent_provider(MailboxAccount(email="x@icloud.com", provider="icloud"), "icloud") is True
    assert ec._matches_persistent_provider(MailboxAccount(email="x@outlook.com", provider=""), "outlook") is True
    assert ec._matches_persistent_provider(MailboxAccount(email="x@hotmail.com", provider=""), "outlook") is False
    assert ec._matches_persistent_provider(MailboxAccount(email="x@other.com", provider=""), "other") is False


def test_change_email_request_with_transport_and_session_cookie() -> None:
    account = {"session_token": "st", "access_token": "at"}
    resp = SimpleNamespace(
        status_code=200, json=lambda: {"success": True, "eligible": True, "eligibility_type": "password"}
    )
    seen = []

    def transport(path, payload, headers, timeout, proxy):
        seen.append((path, payload, headers.get("Cookie")))
        return resp

    out = ec.check_change_email_eligibility(account, transport=transport, proxy="http://p:1")
    assert out["ok"] is True and out["eligible"] is True and seen[0][0] == ec.CHANGE_EMAIL_ELIGIBILITY
    assert seen[0][2] == "__Secure-next-auth.session-token=st"

    # missing cookie -> short circuit without calling transport
    no_cookie = ec.change_email_begin({}, "new@x.com", transport=transport)
    assert no_cookie["ok"] is False and no_cookie["error"] == "missing_session_cookie"

    # business failure (success: False) and HTTP error
    bad_resp = SimpleNamespace(status_code=400, json=lambda: {"success": False, "message": "bad request"})
    out = ec.change_email_verify(account, "new@x.com", "123456", transport=lambda *a: bad_resp)
    assert out["ok"] is False and out["error"] == "bad request"

    # json parse failure tolerated
    broken = SimpleNamespace(status_code=200, json=lambda: (_ for _ in ()).throw(ValueError("not json")))
    assert ec._json_response(broken) == {}


def test_change_email_request_uses_protocol_session_when_no_transport(monkeypatch) -> None:
    closed = []
    posted = []

    class FakeSession:
        def get(self, url, **kw):
            posted.append(("GET", url))
            return SimpleNamespace(status_code=200, json=lambda: {"success": True})

        def post(self, url, **kw):
            posted.append(("POST", url))
            return SimpleNamespace(status_code=200, json=lambda: {"success": True})

        def close(self):
            closed.append(True)

    monkeypatch.setattr(ec, "_new_protocol_session", lambda **kw: FakeSession())
    monkeypatch.setattr(ec, "_apply_tls_fingerprint", lambda s, cfg: None)
    monkeypatch.setattr(ec, "auth_impersonate", lambda: "chrome")
    account = {"session_token": "st"}
    assert ec.check_change_email_eligibility(account)["ok"] is True
    assert ec.change_email_begin(account, "n@x.com")["ok"] is True
    assert closed == [True, True] and posted[0][0] == "GET" and posted[1][0] == "POST"


def test_allocate_target_mailboxes_providers(monkeypatch) -> None:
    req = ec.EmailChangeRequest(provider="remail")
    assert ec.allocate_target_mailboxes(req, 0) == []

    import sms_tool.providers.mailbox_remail as mr

    monkeypatch.setattr(
        mr, "_create_remail_mailboxes", lambda args, service_mode="purchase": [_target("a@x.com"), _target("b@x.com")]
    )
    assert len(ec.allocate_target_mailboxes(req, 2)) == 2

    # wrong count raises
    monkeypatch.setattr(mr, "_create_remail_mailboxes", lambda args, service_mode="purchase": [_target()])
    with pytest.raises(RuntimeError, match="provider returned"):
        ec.allocate_target_mailboxes(req, 2)

    import sms_tool.providers.mailbox_cfworker as cf

    monkeypatch.setattr(cf, "_create_cfworker_mailboxes", lambda args: [_target("c@x.com")])
    assert ec.allocate_target_mailboxes(ec.EmailChangeRequest(provider="cloudflare"), 1)[0].email == "c@x.com"

    import sms_tool.providers.mailbox_smailr as sm

    monkeypatch.setattr(sm, "create_smailr_mailboxes", lambda **kw: [_target("s@x.com")])
    assert ec.allocate_target_mailboxes(ec.EmailChangeRequest(provider="smailr"), 1)[0].email == "s@x.com"

    # persistent outlook pool: insufficient -> ValueError
    monkeypatch.setattr(ec, "load_mailbox_pool", lambda args: [_target("o@outlook.com"), _target("h@hotmail.com")])
    assert ec.allocate_target_mailboxes(ec.EmailChangeRequest(provider="outlook"), 1)[0].email == "o@outlook.com"
    with pytest.raises(ValueError, match="insufficient"):
        ec.allocate_target_mailboxes(ec.EmailChangeRequest(provider="outlook"), 2)

    with pytest.raises(ValueError, match="unsupported"):
        ec.allocate_target_mailboxes(ec.EmailChangeRequest(provider="unknown"), 1)


def test_change_one_account_success_and_failure_stages(monkeypatch) -> None:
    req = ec.EmailChangeRequest(provider="outlook")
    account = {"email": "old@x.com", "session_token": "st"}
    target = _target()

    assert ec.change_one_account({}, target, req)["error"] == "missing_email"
    assert (
        ec.change_one_account({"email": "same@x.com"}, _target("same@x.com"), req)["error"]
        == "target_email_same_as_current"
    )

    def make_deps(**overrides):
        calls = {"relogin": 0}

        def relogin(payload, proxy=None, timeout=None, **kw):
            calls["relogin"] += 1
            if calls["relogin"] == 1:
                return overrides.get("old_login", {"ok": True, "_verified_data": dict(payload)})
            return overrides.get("new_login", {"ok": True})

        monkeypatch.setattr(ec, "change_email_begin", lambda *a, **k: overrides.get("begun", {"ok": True}))
        monkeypatch.setattr(ec, "change_email_verify", lambda *a, **k: overrides.get("verified", {"ok": True}))
        monkeypatch.setattr(
            ec,
            "check_change_email_eligibility",
            lambda *a, **k: overrides.get(
                "eligibility", {"ok": True, "eligible": True, "eligibility_type": "password"}
            ),
        )

        def poll(*a, **k):
            code = overrides.get("otp", "123456")
            if code is None:
                raise RuntimeError("poll crash")
            return code

        monkeypatch.setattr(ec, "poll_email_otp", poll)
        monkeypatch.setattr(ec, "migrate_account_email", lambda *a, **k: overrides.get("migrate", True))
        liveness = lambda *a, **k: overrides.get("live", {"ok": True, "status_code": 200})
        return relogin, liveness

    relogin, liveness = make_deps()
    ok = ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)
    assert ok["ok"] is True and ok["stage"] == "completed"

    relogin, liveness = make_deps(old_login={"ok": False, "error": "old bad"})
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "old_login"

    relogin, liveness = make_deps(eligibility={"ok": False, "error": "ineligible"})
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "eligibility"

    relogin, liveness = make_deps(eligibility={"ok": True, "eligible": True, "eligibility_type": "google"})
    assert (
        ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["error"]
        == "social_account_change_not_supported"
    )

    relogin, liveness = make_deps(begun={"ok": False})
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "begin"

    relogin, liveness = make_deps(otp="")  # otp_timeout (empty code, no exception)
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["error"] == "otp_timeout"

    relogin, liveness = make_deps(otp=None)  # poll raises
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "otp"

    relogin, liveness = make_deps(verified={"ok": False})
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "verify"

    relogin, liveness = make_deps(new_login={"ok": False, "error": "relogin bad"})
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "relogin"

    relogin, liveness = make_deps(live={"ok": False, "status_code": 401})
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "liveness"

    relogin, liveness = make_deps(migrate=False)
    assert ec.change_one_account(account, target, req, relogin=relogin, liveness=liveness)["stage"] == "storage"


def test_change_email_batch_and_load_accounts(monkeypatch) -> None:
    req = ec.EmailChangeRequest(provider="outlook", workers=4)
    assert ec.change_email_batch([], req)["ok"] is True

    monkeypatch.setattr(
        ec,
        "change_one_account",
        lambda acct, mb, r, **kw: (
            {"ok": True, "email": acct["email"]}
            if acct["email"] != "b@x.com"
            else (_ for _ in ()).throw(ValueError("bad"))
        ),
    )
    out = ec.change_email_batch(
        [{"email": "a@x.com"}, {"email": "b@x.com"}],
        req,
        allocate=lambda r, n: [_target("1@x.com"), _target("2@x.com")],
    )
    assert out["total"] == 2 and out["success"] == 1 and out["failed"] == 1

    monkeypatch.setattr(
        ec,
        "list_account_records",
        lambda **kw: [{"email": "a@x.com", "raw_json": "{}"}, {"email": "b@x.com", "raw_json": "{}"}],
    )
    assert len(ec.load_change_email_accounts()) == 2
    assert len(ec.load_change_email_accounts(["A@x.com"])) == 1
