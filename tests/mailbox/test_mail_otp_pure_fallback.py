"""Pure-Python fallback tests for ``sms_tool.mailbox_vocab.mail_otp``.

The module prefers the Rust ``mail_otp`` unit when built; these tests force the
pure-Python fallback so its sender/recipient/noise filters and candidate
selection are exercised directly (and spot-check parity with native).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sms_tool.mailbox_vocab import mail_otp as mo


@pytest.fixture
def pure(monkeypatch):
    monkeypatch.setattr(mo, "_NATIVE_MAIL_OTP", None)
    return mo


def _msg(
    subject="Your ChatGPT code", code="123456", sender="noreply@openai.com", to="user@outlook.com", ts="", mid="m1"
):
    body = f"Your verification code is {code}" if code else subject
    out = {
        "id": mid,
        "subject": subject,
        "bodyPreview": body,
        "body": {"content": body},
        "from": sender,
    }
    if to:
        out["toRecipients"] = [{"emailAddress": {"address": to}}]
    if ts:
        out["receivedDateTime"] = ts
    return out


def test_extract_otp_from_text_filters_noise_and_fake_context(pure) -> None:
    assert pure.extract_otp_from_text("") == ""
    assert pure.extract_otp_from_text(None) == ""
    assert pure.extract_otp_from_text("Your ChatGPT verification code is 482913.") == "482913"
    # 6 digits embedded in hex or an email or CSS are skipped
    assert pure.extract_otp_from_text("hash abc123456def code") == ""
    assert pure.extract_otp_from_text("user123456@example.com code") == ""
    assert pure.extract_otp_from_text("color: #482913; background") == ""
    assert pure.extract_otp_from_text("width: 482913px") == ""
    assert pure.extract_otp_from_text("#482913") == ""
    # HTML comments/styles stripped
    assert pure.extract_otp_from_text("<style>.x{color:123456}</style>Your code is 654321") == "654321"


def test_message_id_and_received_timestamp(pure) -> None:
    assert pure.message_id(None) == ""
    assert pure.message_id({"message_id": "  abc "}) == "abc"
    assert pure.message_received_ts({}) == 0
    assert pure.message_received_ts({"receivedDateTime": "not-a-date"}) == 0
    assert pure.message_received_ts({"receivedDateTime": "2026-01-01T00:00:00Z"}) == 1767225600


def test_email_otp_candidate_sender_recipient_and_keyword_gates(pure) -> None:
    mbox = SimpleNamespace(email="user@outlook.com", provider="graph")
    good = _msg(ts="2026-01-02T00:00:00Z", mid="m-good")
    assert pure.email_otp_candidate(mbox, good, keyword="code", issued_after_unix=1767225600)["otp"] == "123456"

    # too old
    assert pure.email_otp_candidate(mbox, good, issued_after_unix=1799999999) is None
    # wrong sender domain (requires openai filter on graph)
    assert pure.email_otp_candidate(mbox, _msg(sender="attacker@evil.example"), keyword="code") is None
    # bad bounce sender
    assert pure._bad_otp_sender("support@tm1.openai.com") is True
    assert pure._bad_otp_sender("bounces+xyz@tm1.openai.com") is False
    # missing keyword
    assert pure.email_otp_candidate(mbox, _msg(subject="Hello"), keyword="hello") is not None
    assert pure.email_otp_candidate(mbox, _msg(subject="Hello"), keyword="unrelated") is None
    # wrong recipient
    assert pure.email_otp_candidate(mbox, _msg(to="someone@else.com")) is None
    assert pure.email_otp_candidate(mbox, _msg(code=""), keyword="code") is None


def test_sender_and_recipient_helpers(pure) -> None:
    msg = {
        "from": "From Header",
        "sender": {"emailAddress": {"address": "s@x.com"}},
        "internetMessageHeaders": [{"name": "Reply-To", "value": "r@x.com"}],
    }
    sender = pure._message_sender(msg)
    assert "s@x.com" in sender and "r@x.com" in sender and "from header" in sender
    assert pure._sender_has_address("no address here") is False
    assert pure._allowed_otp_sender("OpenAI <noreply@openai.com>") is True

    recipients = pure._message_recipients(
        {
            "toRecipients": [{"emailAddress": {"address": "A@B.com"}}],
            "internetMessageHeaders": [{"name": "delivered-to", "value": "c@d.com"}],
        }
    )
    assert recipients == {"a@b.com", "c@d.com"}
    assert pure._canonical_mailbox_email(" A@B.COM ") == "a@b.com"
    assert pure._canonical_mailbox_email("bad") == ""
    assert pure._canonical_mailbox_email("@b.com") == ""
    assert pure._recipient_matches_mailbox("A@b.com", {"a@B.com"}) is True
    assert pure._recipient_matches_mailbox("", {"a@b.com"}) is False

    assert pure._requires_openai_sender_filter(SimpleNamespace(provider="", email="x@gmail.com")) is True
    assert pure._requires_openai_sender_filter(SimpleNamespace(provider="remail", email="x@custom.invalid")) is False


def test_fake_otp_context_and_candidate_is_newer(pure) -> None:
    assert pure._looks_fake_otp_context("verification code 123456") is False
    assert pure._message_looks_fake_otp_noise("your code is 123456") is False
    assert pure.candidate_is_newer(None, None) is False
    assert pure.candidate_is_newer({"otp": "1"}, None) is True
    assert pure.candidate_is_newer({"received_ts": 20}, {"received_ts": 10}) is True
    assert pure.candidate_is_newer({"id": "b"}, {"id": "a"}) is True
    assert pure.candidate_is_newer({"id": "a"}, {"id": "a"}) is False

    assert pure._pick_newer_candidate(None, {"a": 1}) == {"a": 1}
    latest = {"otp": "1", "received_ts": 10}
    newer = {"otp": "2", "received_ts": 20}
    assert pure._pick_newer_candidate(latest, newer) is newer
    assert pure._pick_newer_candidate(latest, {"otp": "3", "received_ts": 5}) is latest
    assert pure._pick_newer_candidate({"otp": "1"}, {"otp": "2"})["otp"] == "2"


def test_pick_latest_otp_candidate_pure_python_pass(pure) -> None:
    older = _msg(code="111111", ts="2026-01-02T00:00:00Z", mid="m1")
    newer = _msg(code="222222", ts="2026-01-03T00:00:00Z", mid="m2")
    picked = pure.pick_latest_otp_candidate(
        [newer, older],
        mailbox_email="user@outlook.com",
        requires_sender_filter=True,
        keyword="code",
        issued_after_unix=1767225600,
        seen_message_ids=(),
    )
    assert picked and picked["otp"] == "222222"

    # seen id skipped -> falls back to older
    picked2 = pure.pick_latest_otp_candidate(
        [newer, older],
        mailbox_email="user@outlook.com",
        requires_sender_filter=True,
        keyword="code",
        seen_message_ids=("m2",),
    )
    assert picked2 and picked2["otp"] == "111111"

    # excluded otp skipped, seen_message_received_ts filters old messages
    assert pure.pick_latest_otp_candidate([newer], excluded_otps=("222222",)) is None
    assert pure.pick_latest_otp_candidate([older], seen_message_received_ts=1900000000) is None
    assert pure.pick_latest_otp_candidate([]) is None
