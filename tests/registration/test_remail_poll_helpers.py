"""Offline replay tests for the stage helpers extracted out of `_poll_remail_otp` (D5)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sms_tool.mailbox_vocab.types import MailboxAccount
from sms_tool.providers import mailbox_remail as remail

_MAILBOX = MailboxAccount(email="target@example.test", provider="remail", token="svc")
_OPENAI_STRUCTURED_SENDER = "otp@tm1.openai.com"
_OPENAI_TEXT_SENDER = "noreply@tm.openai.com"


def _item(
    msg_id: str,
    *,
    code: str = "",
    received: str = "2026-12-20T10:00:00Z",
    subject: str = "Your ChatGPT code",
    recipient: str = "target@example.test",
    sender: str = _OPENAI_STRUCTURED_SENDER,
    preview: str = "",
) -> dict:
    return {
        "id": msg_id,
        "recipient": recipient,
        "sender": sender,
        "verificationCode": code,
        "receivedAt": received,
        "subject": subject,
        "bodyPreview": preview,
    }


def _structured(mb, items, *, keyword="", issued_after_unix=0, excluded_otps=(), seen_message_id=""):
    return remail._remail_structured_otp_code(
        mb,
        items,
        keyword=keyword,
        issued_after_unix=issued_after_unix,
        excluded_otps=excluded_otps,
        seen_message_id=seen_message_id,
    )


def test_structured_fast_path_picks_the_newest_trusted_code():
    items = [
        _item("m1", code="111222", received="2026-12-20T10:00:00Z"),
        _item("m2", code="333444", received="2026-12-20T10:05:00Z"),
    ]
    assert _structured(_MAILBOX, items) == "333444"


def test_structured_fast_path_skips_untrusted_shapes():
    items = [
        _item("wrong-recipient", code="111222", recipient="other@example.test"),
        _item("wrong-sender", code="111222", sender="phish@evil.example"),
        _item("non-digit", code="ABC123"),
        _item("seen", code="111222"),
        _item("excluded", code="555666"),
        _item("old", code="111222", received="2026-12-20T09:00:00Z"),
        _item("ok", code="777888", received="2026-12-20T10:00:00Z"),
    ]
    result = _structured(
        _MAILBOX,
        items,
        issued_after_unix=1797758000,
        excluded_otps={"555666"},
        seen_message_id="seen",
    )
    assert result == "777888"


def test_structured_fast_path_applies_keyword_but_keeps_chatgpt_subject_override():
    items = [
        _item("localized", code="111222", subject="Sie haben einen Code"),
        _item("chatgpt", code="333444", subject="ChatGPT login verification"),
    ]
    assert _structured(_MAILBOX, items, keyword="chatgpt") == "333444"
    assert _structured(_MAILBOX, items[:1], keyword="chatgpt") == ""


def test_poll_code_falls_back_to_normalized_text_extraction():
    response = {
        "items": [
            _item(
                "text",
                code="",
                sender=_OPENAI_TEXT_SENDER,
                preview="Your ChatGPT verification code is 482913",
                received="2026-12-20T10:05:00Z",
            )
        ]
    }
    code = remail._remail_poll_code(
        _MAILBOX,
        response,
        keyword="",
        issued_after_unix=0,
        excluded_otps=(),
        seen_message_id="",
        subject_keyword="",
    )
    assert code == "482913"


def test_poll_code_returns_none_without_a_candidate():
    response = {"items": [_item("noise", code="", preview="hello")]}
    assert (
        remail._remail_poll_code(
            _MAILBOX,
            response,
            keyword="",
            issued_after_unix=0,
            excluded_otps=(),
            seen_message_id="",
            subject_keyword="",
        )
        is None
    )


def test_poll_code_ignores_non_dict_payloads():
    assert (
        remail._remail_poll_code(
            _MAILBOX, None, keyword="", issued_after_unix=0, excluded_otps=(), seen_message_id="", subject_keyword=""
        )
        is None
    )
    assert (
        remail._remail_structured_otp_code(
            _MAILBOX, [None, "x"], keyword="", issued_after_unix=0, excluded_otps=(), seen_message_id=""
        )
        == ""
    )


def test_poll_interval_schedule_matches_the_documented_curve():
    assert remail._remail_poll_interval(1.0, 0.0) == 1.0
    assert remail._remail_poll_interval(1.0, 4.9) == 1.0
    assert remail._remail_poll_interval(1.0, 5.0) == 1.5
    assert remail._remail_poll_interval(1.0, 14.9) == 1.5
    assert remail._remail_poll_interval(1.0, 15.0) == 3.0
    assert remail._remail_poll_interval(2.0, 15.0) == 3.0
    assert remail._remail_poll_interval(0.5, 15.0) == 1.5


def test_next_interval_applies_server_hint_fetch_status_and_unchanged_mail_backoff():
    interval, prev_error, last_received = remail._remail_next_poll_interval(
        1.0,
        {"next_allowed_delay": 4.0, "last_status": "ready", "last_received_at": "2026-12-20T10:00:00Z"},
        "",
        "2026-12-20T10:00:00Z",
        1.0,
    )
    assert interval == 4.0
    assert prev_error == ""
    assert last_received == "2026-12-20T10:00:00Z"

    interval, prev_error, last_received = remail._remail_next_poll_interval(
        1.0,
        {
            "next_allowed_delay": 0.0,
            "last_status": "abnormal",
            "last_safe_error": "upstream timeout",
            "last_received_at": "new",
        },
        "",
        "old",
        1.0,
    )
    assert interval == 3.0
    assert prev_error == "upstream timeout"
    assert last_received == "new"

    interval, _, _ = remail._remail_next_poll_interval(
        1.0,
        {"next_allowed_delay": 0.0, "last_status": "pending", "last_received_at": "new"},
        "",
        "old",
        1.0,
    )
    assert interval == 2.0


def test_proxy_candidates_are_deduplicated_and_ranked(monkeypatch):
    class _Tracker:
        def rank(self, candidates):
            return [c for c in reversed(candidates)]

    monkeypatch.setattr(remail, "_remail_proxy_tracker", lambda: _Tracker())
    candidates, tracker = remail._remail_poll_proxy_candidates("p1", ["p2", "p1", "  ", "p3"])
    assert candidates == ["p3", "p1", "p2"]
    assert tracker is not None

    candidates, tracker = remail._remail_poll_proxy_candidates("", [])
    assert candidates == [""]
    assert tracker is not None

    def _boom():
        raise OSError("tracker unavailable")

    monkeypatch.setattr(remail, "_remail_proxy_tracker", _boom)
    candidates, tracker = remail._remail_poll_proxy_candidates(None, None)
    assert candidates == [""]
    assert tracker is None


def test_rotate_proxy_advances_and_wraps():
    assert remail._remail_rotate_proxy(["a", "b", "c"], 0) == (1, "b")
    assert remail._remail_rotate_proxy(["a", "b", "c"], 2) == (0, "a")
    assert remail._remail_rotate_proxy(["a"], 0) == (0, "a")
    assert remail._remail_rotate_proxy([], 0) == (0, "")


def test_poll_replay_returns_structured_code_without_network(monkeypatch):
    calls: list[str] = []
    sleeps: list[float] = []

    def fake_pickup(mailbox, proxy=None):
        calls.append(str(proxy))
        return {
            "items": [_item("m1", code="333444", received="2026-12-20T10:05:00Z")],
            "fetch": {"lastStatus": "ready", "lastReceivedAt": "2026-12-20T10:05:00Z"},
        }

    monkeypatch.setattr(remail, "_remail_preflight_enabled", lambda: False)
    monkeypatch.setattr(remail, "_pickup_remail_messages_with_recovery", fake_pickup)
    monkeypatch.setattr(remail, "_remail_otp_poll_interval", lambda: 0.5)
    monkeypatch.setattr(remail.time, "sleep", lambda seconds: sleeps.append(float(seconds)))
    monkeypatch.setattr(remail.ports, "progress_dots_enabled", lambda: False)

    assert remail._poll_remail_otp(_MAILBOX, timeout=5, proxy="p1") == "333444"
    assert calls == ["p1"]
    assert sleeps and sleeps[0] == 0.5


def test_poll_replay_rotates_proxy_on_transport_failure(monkeypatch):
    calls: list[str] = []
    attempts = {"count": 0}

    def fake_pickup(mailbox, proxy=None):
        attempts["count"] += 1
        calls.append(str(proxy))
        if attempts["count"] == 1:
            raise remail.ReMailTransportError(email=mailbox.email, proxy=str(proxy or ""), attempts=1, detail="timeout")
        return {"items": [_item("m2", code="777888", received="2026-12-20T10:05:00Z")]}

    monkeypatch.setattr(remail, "_remail_preflight_enabled", lambda: False)
    monkeypatch.setattr(remail, "_pickup_remail_messages_with_recovery", fake_pickup)
    monkeypatch.setattr(remail, "_remail_otp_poll_interval", lambda: 0.5)
    monkeypatch.setattr(remail, "_remail_transport_attempts", lambda: 3)
    monkeypatch.setattr(remail, "_remail_transport_backoff", lambda attempt: 0.0)
    monkeypatch.setattr(remail.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(remail.ports, "progress_dots_enabled", lambda: False)
    monkeypatch.setattr(
        remail, "_remail_proxy_tracker", lambda: SimpleNamespace(rank=lambda c: c, record=lambda *a, **k: None)
    )

    code = remail._poll_remail_otp(_MAILBOX, timeout=5, proxy="p1", proxy_candidates=["p2"])
    assert code == "777888"
    assert calls == ["p1", "p2"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
