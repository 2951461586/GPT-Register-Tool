from types import SimpleNamespace
from typing import Any, cast

from sms_tool.accounts import account_2fa
from sms_tool.mailbox.types import MailboxAccount
from sms_tool.registration.handlers import RegistrationEmailWorkflow
from sms_tool.registration.state import RegistrationStateMachine


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.get_calls = []
        self.post_calls = []

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        if url.endswith("/mfa_info"):
            enabled = len([call for call in self.get_calls if call[0].endswith("/mfa_info")]) > 1
            return FakeResponse({"mfa_enabled": enabled, "factors": {"totp": enabled}})
        raise AssertionError(url)

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        if url.endswith("/mfa/enroll"):
            return FakeResponse({"secret": "JBSWY3DPEHPK3PXPJBSWY3DP", "session_id": "sid"})
        if url.endswith("/activate_enrollment"):
            return FakeResponse({"success": True})
        raise AssertionError(url)


def test_newly_registered_session_uses_inline_totp_enrollment():
    session = FakeSession()
    result = account_2fa.setup_totp_2fa(
        session=session,
        email="icloud@example.com",
        access_token="at",
        did="did",
        base_headers={"user-agent": "test"},
        poll_otp_fn=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("OTP fallback must not run")),
    )
    assert result["ok"] is True
    assert result["totp_secret"] == "JBSWY3DPEHPK3PXPJBSWY3DP"
    assert [url for url, _ in session.post_calls] == [
        "https://chatgpt.com/backend-api/accounts/mfa/enroll",
        "https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment",
    ]


def test_recent_auth_failure_uses_existing_account_reauth_callback():
    class ReauthSession(FakeSession):
        def post(self, url, **kwargs):
            if url.endswith("/mfa/enroll") and kwargs["headers"]["Authorization"] == "Bearer stale-at":
                self.post_calls.append((url, kwargs))
                return FakeResponse({"error": "recent_auth_required"}, status_code=401)
            return super().post(url, **kwargs)

    session = ReauthSession()
    reauth_calls = []
    result = account_2fa.setup_totp_2fa(
        session=session,
        email="icloud@example.com",
        access_token="stale-at",
        did="did",
        base_headers={"user-agent": "test"},
        poll_otp_fn=lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("legacy fallback must not run")),
        reauth_login_fn=lambda: reauth_calls.append(True) or "fresh-at",
    )

    assert result["ok"] is True
    assert result["access_token"] == "fresh-at"
    assert reauth_calls == [True]
    enroll_headers = [
        kwargs["headers"]["Authorization"] for url, kwargs in session.post_calls if url.endswith("/mfa/enroll")
    ]
    assert enroll_headers == ["Bearer stale-at", "Bearer fresh-at"]


def test_icloud_registration_reuses_mailbox_for_reauth_otp(monkeypatch):
    polled = {}

    class MailboxService:
        def poll_otp(self, mailbox, **kwargs):
            polled.update({"mailbox": mailbox, **kwargs})
            return "654321"

    class Operations:
        otp_poll = SimpleNamespace(subject_keywords="OpenAI")

        @staticmethod
        def _sanitize_text(value):
            return str(value)

    workflow = RegistrationEmailWorkflow(
        RegistrationStateMachine(lambda *args: None),
        # The stub carries only the two members this path reads; the real
        # ``RegistrationOperations`` is a 40-field seam this test never enters.
        operations=cast(Any, Operations()),
    )
    workflow.runtime.success = True
    workflow.runtime.access_token = "at"
    workflow.runtime.email_code = "123456"
    workflow.runtime.mailbox = MailboxAccount(
        email="icloud@example.com",
        provider="icloud_url",
        token="https://mail.example/receive",
    )
    workflow.runtime.mailbox_service = MailboxService()
    workflow.runtime.session = object()
    workflow.runtime.username = "icloud@example.com"
    workflow.runtime.device_id = "did"

    def fake_setup(**kwargs):
        assert kwargs["excluded_otps"] == {"123456"}
        assert kwargs["poll_otp_fn"]("icloud@example.com", issued_after_unix=10, excluded_otps={"123456"}) == "654321"
        return {"ok": True, "totp_secret": "SECRET", "access_token": "fresh-at"}

    monkeypatch.setattr(account_2fa, "setup_totp_2fa", fake_setup)
    workflow.enroll_totp()

    assert workflow.runtime.totp_secret == "SECRET"
    assert workflow.runtime.access_token == "fresh-at"
    assert polled["mailbox"].provider == "icloud_url"
    assert polled["excluded_otps"] == {"123456"}


def test_trigger_password_reauth_targets_chatgpt_base():
    class ReauthFakeResponse(FakeResponse):
        def raise_for_status(self):
            return None

    posted = []

    class CaptureSession:
        def post(self, url, **kwargs):
            posted.append((url, kwargs))
            return ReauthFakeResponse({"url": "https://auth.openai.com/authorize?x=1"})

    auth_url = account_2fa._trigger_password_reauth(
        CaptureSession(),
        csrf_token="csrf-1",
        email="user@example.com",
        did="did-1",
        base_headers={},
    )
    assert auth_url == "https://auth.openai.com/authorize?x=1"
    assert posted[0][0].startswith("https://chatgpt.com/api/auth/signin/openai?")


def test_mfa_headers_follow_active_geo_locale_and_otp_validate_avoids_chatgpt_only_ids():
    from sms_tool.transport.auth_headers import set_fingerprint_geo

    set_fingerprint_geo("JP")
    try:
        headers = account_2fa._mfa_chatgpt_headers("at-1", "did-1", {}, include_content_type=True)
        assert headers["oai-language"] == "ja-JP"
        assert headers["oai-device-id"] == "did-1"
        assert headers["Authorization"] == "Bearer at-1"
    finally:
        set_fingerprint_geo("US")

    class OkResp(FakeResponse):
        def raise_for_status(self):
            return None

    posted = []

    class CaptureSession:
        def post(self, url, **kwargs):
            posted.append((url, kwargs))
            return OkResp({"continue_url": "https://chatgpt.com/api/auth/callback/openai"})

    cont = account_2fa._validate_email_otp(CaptureSession(), "123456", {"oai-device-id": "leaked"})
    assert cont.startswith("https://chatgpt.com/")
    sent_headers = {k.lower(): v for k, v in posted[0][1]["headers"].items()}
    assert "x-access-flow-invocation-id" in sent_headers
    assert "oai-device-id" not in sent_headers
    assert "oai-session-id" not in sent_headers


def test_setup_totp_2fa_skip_mfa_info_probes_avoids_pre_and_post_get(monkeypatch):
    from unittest.mock import patch

    secret = "JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP"
    mfa_info_calls = {"n": 0}

    def fail_if_mfa_info(*_a, **_k):
        mfa_info_calls["n"] += 1
        return {"factors": []}

    class InlineSession:
        def __init__(self):
            self.post_calls = []

        def post(self, url, **kwargs):
            self.post_calls.append(url)
            if url.endswith("/enroll"):
                return FakeResponse({"session_id": "fac-1", "secret": secret})
            if url.endswith("/activate_enrollment"):
                return FakeResponse({"success": True})
            raise AssertionError(f"unexpected POST {url}")

    sess = InlineSession()
    with patch.object(account_2fa, "_mfa_info", side_effect=fail_if_mfa_info):
        res = account_2fa._enroll_and_activate_inline(
            sess,
            access_token="at-fresh",
            did="did-fresh",
            base_headers={},
            skip_mfa_info_probes=True,
        )

    assert res["ok"] is True
    assert res["totp_secret"] == secret
    assert mfa_info_calls["n"] == 0
    assert len(sess.post_calls) == 2


def test_finalize_enroll_totp_sets_skip_mfa_info_probes_for_new_accounts_only(monkeypatch):
    from sms_tool.registration.state import RegistrationStateMachine

    class Operations:
        otp_poll = SimpleNamespace(subject_keywords="OpenAI")

        @staticmethod
        def _sanitize_text(value):
            return str(value)

    seen: list[tuple[bool, bool]] = []

    for existing in (False, True):
        workflow = RegistrationEmailWorkflow(
            RegistrationStateMachine(lambda *args: None),
            operations=cast(Any, Operations()),
        )
        workflow.runtime.success = True
        workflow.runtime.access_token = "at"
        workflow.runtime.device_id = "did"
        workflow.runtime.session = object()
        workflow.runtime.username = "user@example.com"
        workflow.runtime.mailbox = MailboxAccount(
            email="user@example.com",
            provider="icloud_url",
            token="https://mail.example/receive",
        )
        workflow.runtime.mailbox_service = SimpleNamespace(poll_otp=lambda *_a, **_k: "654321")
        workflow.runtime.existing_account = existing

        def fake_setup(**kwargs):
            seen.append((existing, bool(kwargs.get("skip_mfa_info_probes"))))
            return {"ok": True, "totp_secret": "SECRET", "access_token": "at"}

        monkeypatch.setattr(account_2fa, "setup_totp_2fa", fake_setup)
        workflow.enroll_totp()

    assert seen == [(False, True), (True, False)]
