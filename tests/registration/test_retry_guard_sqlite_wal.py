"""SQLite WAL storage backend and legacy JSON auto-migration for ``RegistrationRetryGuard``."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import time

from sms_tool.kernel import account_terminal
from sms_tool.registration import retry_guard as registration_retry_guard
from sms_tool.registration.retry_guard import (
    _STALE_DEAD_END_TTL_SECONDS,
    _STALE_EXPIRED_TTL_SECONDS,
    RegistrationRetryGuard,
)


def _patch_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(registration_retry_guard, "runtime_file", lambda _cfg, name: tmp_path / name)
    monkeypatch.setattr(account_terminal, "runtime_file", lambda _cfg, name: tmp_path / name)


def test_default_guard_uses_sqlite_wal_and_persists_states(tmp_path, monkeypatch):
    _patch_runtime(tmp_path, monkeypatch)
    guard = RegistrationRetryGuard({}, threshold=1, cooldown_seconds=300, otp_pending_quarantine_seconds=3600)
    assert guard.path == tmp_path / "registration_retry_guard.sqlite3"

    guard.mark_dead_end("Dead@Example.com", reason="user_already_exists")
    guard.record("cool@example.com", failure_class="network", error="curl: (28) timed out")
    guard.record("stuck@example.com", failure_class="mailbox", error="email_otp_send_stuck")
    guard.record("stuck@example.com", failure_class="mailbox", error="email_otp_send_stuck")

    with contextlib.closing(sqlite3.connect(str(guard.path))) as conn:
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert str(mode).lower() == "wal"

    reloaded = RegistrationRetryGuard({}, threshold=1, cooldown_seconds=300, otp_pending_quarantine_seconds=3600)
    assert reloaded.dead_end_emails() == {"dead@example.com"}
    assert account_terminal.read_retry_guard_dead_end_emails({}) == {"dead@example.com"}
    assert reloaded.quarantined_emails() == {"stuck@example.com"}
    assert reloaded.failure_counts() == {"cool@example.com": 1, "stuck@example.com": 2}
    assert reloaded.blocked_email_states() == {
        "dead@example.com": "dead_end",
        "cool@example.com": "cooldown",
        "stuck@example.com": "otp_pending_quarantine",
    }


def test_legacy_json_auto_migrates_once_and_success_clears_sqlite_truth(tmp_path, monkeypatch):
    _patch_runtime(tmp_path, monkeypatch)
    now = int(time.time())
    legacy_path = tmp_path / "registration_retry_guard.json"
    legacy_path.write_text(
        json.dumps(
            {
                "legacy_dead@example.com": {
                    "consecutive": 1,
                    "failure_class": "account",
                    "last_error": "user_already_exists",
                    "last_attempt_at": now - 30,
                    "cooldown_until": 0,
                    "dead_end": True,
                    "registration_status": "partial_registered",
                    "dead_end_reason": "user_already_exists",
                },
                "legacy_cool@example.com": {
                    "consecutive": 2,
                    "failure_class": "network",
                    "last_error": "curl: (35) tls",
                    "last_attempt_at": now - 10,
                    "cooldown_until": now + 600,
                },
            }
        ),
        encoding="utf-8",
    )

    # Before SQLite exists, kernel reader still observes legacy JSON.
    assert account_terminal.read_retry_guard_dead_end_emails({}) == {"legacy_dead@example.com"}

    guard = RegistrationRetryGuard({})
    assert guard.check("legacy_dead@example.com")["dead_end"] is True
    assert guard.check("legacy_cool@example.com")["deferred"] is True
    assert (tmp_path / "registration_retry_guard.sqlite3").is_file()

    # Clearing in SQLite must not resurrect from legacy JSON on subsequent reads.
    guard.record("legacy_dead@example.com", success=True)
    assert guard.dead_end_emails() == set()
    assert account_terminal.read_retry_guard_dead_end_emails({}) == set()


def test_sqlite_quarantine_ttl_expiry_restarts_count_and_prunes_stale_rows(tmp_path, monkeypatch):
    _patch_runtime(tmp_path, monkeypatch)
    ttl = 3600
    guard = RegistrationRetryGuard({}, otp_pending_quarantine_seconds=ttl)
    guard.record("q@example.com", failure_class="mailbox", error="email_otp_send_stuck")
    guard.record("q@example.com", failure_class="mailbox", error="email_otp_send_stuck")
    assert guard.check("q@example.com")["quarantined"] is True

    now = int(time.time())
    with contextlib.closing(sqlite3.connect(str(guard.path))) as conn, conn:
        conn.execute(
            "UPDATE registration_retry_guard SET last_attempt_at = ?, quarantine_until = ? WHERE email = ?",
            (now - ttl - 5, now - 5, "q@example.com"),
        )
        conn.execute(
            "INSERT INTO registration_retry_guard (email, consecutive, last_attempt_at, cooldown_until, dead_end) "
            "VALUES (?, 2, ?, ?, 0)",
            ("stale_cool@example.com", now - _STALE_EXPIRED_TTL_SECONDS - 100, now - 100),
        )
        conn.execute(
            "INSERT INTO registration_retry_guard (email, consecutive, last_attempt_at, dead_end, dead_end_reason) "
            "VALUES (?, 1, ?, 1, 'user_already_exists')",
            ("stale_dead@example.com", now - _STALE_DEAD_END_TTL_SECONDS - 100),
        )
        conn.execute(
            "INSERT INTO registration_retry_guard (email, consecutive, last_attempt_at, dead_end, dead_end_reason) "
            "VALUES (?, 1, ?, 1, 'user_already_exists')",
            ("keep_dead@example.com", now - 300),
        )

    assert guard.check("q@example.com")["quarantined"] is False
    assert "q@example.com" not in guard.quarantined_emails()

    # Next stuck observation after TTL expiry must cool down (count=1), not re-quarantine immediately.
    # Prune is throttled per DB path per hour: force the window open for this assertion.
    registration_retry_guard._SQLITE_LAST_PRUNE_AT.clear()
    guard.record("q@example.com", failure_class="mailbox", error="email_otp_send_stuck")
    state = guard.check("q@example.com")
    assert state["otp_pending_count"] == 1
    assert state["quarantined"] is False
    assert state["deferred"] is True

    rows = guard._read()
    assert "stale_cool@example.com" not in rows
    assert "stale_dead@example.com" not in rows
    assert "keep_dead@example.com" in rows


def test_corrupt_sqlite_file_fails_safe_on_read_and_self_heals_on_write(tmp_path):
    db_path = tmp_path / "corrupt.sqlite3"
    db_path.write_bytes(b"not-a-valid-sqlite-or-json-payload")
    guard = RegistrationRetryGuard({}, path=db_path)

    assert guard.dead_end_emails() == set()
    assert guard.check("x@example.com")["dead_end"] is False
    assert account_terminal.read_retry_guard_dead_end_emails(path=db_path) == set()

    guard.mark_dead_end("healed@example.com", reason="user_already_exists")
    assert guard.dead_end_emails() == {"healed@example.com"}
    assert account_terminal.read_retry_guard_dead_end_emails(path=db_path) == {"healed@example.com"}
