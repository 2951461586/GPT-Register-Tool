"""Flow pins for the batch 2FA backfill script (``scripts/batch_enable_2fa.py``).

Three things the 2026-12-17 pass changed and this file keeps honest:

1. **lane A must not pay for lane B's warm-up.**  ``_prime`` (``GET /`` plus
   ``/api/auth/csrf``) only feeds the email-OTP re-login lane; the held-token
   lane needs neither request, and the backfill run hit that lane for every
   account -- two wasted requests each.
2. **no verification probe after activation.**  ``_activate_totp`` already
   raises unless the server answered success, so the extra ``mfa_info`` GET was
   a third request per account that told us nothing.
3. **a passwordless registration is handed no password on lane B.**  Submitting
   the stored password made all 74 accounts of the first pass fail
   ``existing_login_password_verify_failed:401``.

Plus the extracted pieces (``persist_result`` / ``Breakers``) that the old
288-line ``main`` inlined.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
from unittest import mock

_SPEC = importlib.util.spec_from_file_location(
    "batch_enable_2fa", Path(__file__).resolve().parents[2] / "scripts" / "batch_enable_2fa.py"
)
assert _SPEC is not None and _SPEC.loader is not None
b2f = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(b2f)

SECRET = "JBSWY3DPEHPK3PXP"


class _JournalStub:
    def __init__(self) -> None:
        self.entries: list[tuple[str, str, str]] = []

    def append(self, email: str, state: str, secret: str) -> None:
        self.entries.append((email, state, secret))


def test_activation_is_trusted_without_a_verify_probe():
    journal = _JournalStub()
    with (
        mock.patch("sms_tool.accounts.account_2fa._mfa_info", return_value=None) as info,
        mock.patch("sms_tool.accounts.account_2fa._totp_already_enabled", return_value=False),
        mock.patch("sms_tool.accounts.account_2fa._enroll_totp", return_value=(SECRET, "sid")),
        mock.patch("sms_tool.accounts.account_2fa._activate_totp") as activate,
    ):
        result = b2f.enroll_with_token(mock.Mock(), "tok", "did", {}, journal, "a@b.test")
    assert result["ok"] is True
    assert result["mfa_enabled"] is True
    assert result["totp_secret"] == SECRET
    assert info.call_count == 1  # pre-check only
    activate.assert_called_once()
    assert [state for _email, state, _secret in journal.entries] == [
        "enrolled_pending_activate",
        "activated",
    ]


def test_secret_is_journaled_before_activation_runs():
    journal = _JournalStub()

    def fake_activate(*_a, **_k):
        journal.entries.append(("a@b.test", "activate", ""))
        raise RuntimeError("mfa activate HTTP 500")

    with (
        mock.patch("sms_tool.accounts.account_2fa._mfa_info", return_value=None),
        mock.patch("sms_tool.accounts.account_2fa._totp_already_enabled", return_value=False),
        mock.patch("sms_tool.accounts.account_2fa._enroll_totp", return_value=(SECRET, "sid")),
        mock.patch("sms_tool.accounts.account_2fa._activate_totp", side_effect=fake_activate),
    ):
        result = b2f.enroll_with_token(mock.Mock(), "tok", "did", {}, journal, "a@b.test")
    assert result["ok"] is False
    assert result["totp_secret"] == SECRET
    assert [entry[1] for entry in journal.entries] == [
        "enrolled_pending_activate",
        "activate",
        "activate_failed_secret_kept",
    ]


def test_held_token_lane_never_primes_the_session():
    calls = {"prime": 0}

    def prime(*_a, **_k):
        calls["prime"] += 1
        return "csrf"

    candidate = SimpleNamespace(proxy=None)
    account = {
        "email": "a@b.test",
        "access_token": "tok",
        "device_id": "did",
        "mailbox_token": "mb",
    }
    with (
        mock.patch.object(b2f, "_prime", side_effect=prime),
        mock.patch.object(
            b2f, "enroll_with_token", return_value={"ok": True, "state": "enrolled", "totp_secret": SECRET}
        ),
        mock.patch("sms_tool.codex.oauth._mailbox_from_data", return_value=object()),
        mock.patch("sms_tool.proxy.routing.operation_proxy_candidates", return_value=[candidate]),
        mock.patch("sms_tool.registration.sentinel_tokens.set_oai_did_cookie"),
    ):
        result = b2f.run_one(account, _JournalStub(), 1, "")
    assert result["ok"] is True
    assert calls["prime"] == 0


def test_relogin_lane_primes_and_reports_a_missing_csrf():
    with mock.patch.object(b2f, "_prime", return_value=""):
        with pytest.raises(RuntimeError, match="missing_csrf_token"):
            b2f.relogin_with_email_otp(
                mock.Mock(),
                email="a@b.test",
                mailbox=object(),
                device_id="did",
                auth_base="https://auth.openai.com",
                chat_base="https://chatgpt.com",
                base_headers={},
                proxy=None,
                password="",
            )


def test_passwordless_registration_is_handed_no_password():
    with mock.patch("sms_tool.accounts.account_recovery._passwordless_registration", return_value=True):
        assert b2f.login_password({"registration_mode": "passwordless"}, "a@b.test") == ""


def test_a_password_account_keeps_its_stored_password():
    with (
        mock.patch("sms_tool.accounts.account_recovery._passwordless_registration", return_value=False),
        mock.patch("sms_tool.registration.state._stored_registration_password", return_value="pw"),
    ):
        assert b2f.login_password({"registration_mode": "password"}, "a@b.test") == "pw"


def test_ok_with_secret_persists_the_secret():
    result = {"email": "a@b.test", "ok": True, "totp_secret": SECRET}
    with mock.patch.object(b2f, "persist_twofa") as persist:
        b2f.persist_result(result)
    persist.assert_called_once_with("a@b.test", SECRET)
    assert result["persisted"] is True


def test_failure_records_the_error_without_a_secret():
    with mock.patch.object(b2f, "persist_twofa") as persist:
        b2f.persist_result({"email": "a@b.test", "ok": False, "error": "boom"})
    persist.assert_called_once_with("a@b.test", "", "boom")


def test_already_enrolled_records_the_terminal_marker():
    with mock.patch.object(b2f, "persist_twofa") as persist:
        b2f.persist_result({"email": "a@b.test", "ok": True, "state": b2f.ALREADY_ENROLLED_MARKER})
    persist.assert_called_once_with("a@b.test", "", b2f.ALREADY_ENROLLED_MARKER)


def test_pool_death_aborts_on_a_consecutive_streak():
    breakers = b2f.Breakers()
    for _ in range(b2f.POOL_DEAD_STREAK_LIMIT - 1):
        breakers.observe(b2f.POOL_DEAD_MARKER)
    assert breakers.check(1, 10) is False
    # A clean result in between resets the streak -- it is consecutive, not cumulative.
    breakers.observe("")
    for _ in range(b2f.POOL_DEAD_STREAK_LIMIT):
        breakers.observe(b2f.POOL_DEAD_MARKER)
    assert breakers.check(2, 10) is True


def test_transient_outage_pauses_then_aborts_when_the_probe_still_fails():
    breakers = b2f.Breakers()
    for _ in range(b2f.TRANSIENT_STREAK_LIMIT):
        breakers.observe("response 502")
    with (
        mock.patch.object(b2f.time, "sleep") as sleep,
        mock.patch.object(b2f, "_pool_rejects_credentials", return_value=False),
    ):
        assert breakers.check(1, 10) is False
    sleep.assert_called_once_with(b2f.TRANSIENT_COOLDOWN_SECONDS)
    assert breakers.transient_streak == 0
    for _ in range(b2f.TRANSIENT_STREAK_LIMIT):
        breakers.observe("response 502")
    with (
        mock.patch.object(b2f.time, "sleep"),
        mock.patch.object(b2f, "_pool_rejects_credentials", return_value=True),
    ):
        assert breakers.check(2, 10) is True


def test_session_circuit_sleeps_its_own_retry_after():
    breakers = b2f.Breakers()
    breakers.observe(f"{b2f.SESSION_CIRCUIT_MARKER} retry_after=42s")
    with mock.patch.object(b2f.time, "sleep") as sleep:
        assert breakers.check(1, 10) is False
    sleep.assert_called_once_with(42)
    assert breakers.session_circuit_text == ""


def test_session_circuit_gives_up_after_max_waits():
    breakers = b2f.Breakers()
    breakers.session_waits = b2f.SESSION_CIRCUIT_MAX_WAITS
    breakers.observe(b2f.SESSION_CIRCUIT_MARKER)
    with mock.patch.object(b2f.time, "sleep") as sleep:
        assert breakers.check(1, 10) is True
    sleep.assert_not_called()
