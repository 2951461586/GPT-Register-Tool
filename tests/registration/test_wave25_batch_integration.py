"""Batch-level wiring of the 2027-01-02 changes.

The pieces (per-exit 429 circuit, tiered proxy cooldown, cross-ledger egress
reputation, pinned protocol backend) each have a unit test. This file drives
them through the batch entry points so a broken wire -- a health record that
never reaches the ranking, an identity that never re-binds on a worker thread --
is caught here instead of in a live batch.
"""

from __future__ import annotations

import threading

import pytest

from sms_tool.accounts.account_identity import (
    account_identity,
    bind_account_identity,
    create_registration_identity,
)
from sms_tool.proxy.health import ProxyHealthTracker
from sms_tool.registration import batch_runner
from sms_tool.transport import http_backend

EXIT_A = "http://user-region-us:secret@gateway.example.com:8000"
EXIT_B = "http://user-region-de:secret@gateway.example.com:8000"


@pytest.fixture()
def runtime_config(tmp_path):
    return {"runtime": {"directory": str(tmp_path)}}


def test_a_403_attempt_demotes_the_exit_in_the_batch_ranking(runtime_config, monkeypatch):
    monkeypatch.setattr(batch_runner, "CFG", runtime_config)
    for _ in range(3):
        batch_runner._record_attempt_proxy_outcome(
            EXIT_A, {"success": False, "error": "cf_challenge 403"}, "network", True
        )
    tracker = ProxyHealthTracker(runtime_config)

    assert tracker.cooldown_remaining(EXIT_A) > 0
    assert tracker.cooldown_remaining(EXIT_B) == 0
    assert tracker.rank([EXIT_A, EXIT_B])[0] == EXIT_B


def test_a_success_clears_the_cooldown_and_returns_the_exit_to_the_pool(runtime_config, monkeypatch):
    monkeypatch.setattr(batch_runner, "CFG", runtime_config)
    for _ in range(3):
        batch_runner._record_attempt_proxy_outcome(
            EXIT_A, {"success": False, "error": "cf_challenge 403"}, "network", True
        )
    batch_runner._record_attempt_proxy_outcome(EXIT_A, {"success": True}, "", True)

    tracker = ProxyHealthTracker(runtime_config)
    assert tracker.cooldown_remaining(EXIT_A) == 0
    assert tracker.rank([EXIT_A, EXIT_B])[0] == EXIT_A


def test_a_non_attributed_failure_never_reaches_the_health_journal(runtime_config, monkeypatch):
    """An account/mailbox failure says nothing about the exit (the attribution rule)."""
    monkeypatch.setattr(batch_runner, "CFG", runtime_config)
    batch_runner._record_attempt_proxy_outcome(EXIT_A, {"success": False, "error": "mailbox_timeout"}, "mailbox", False)

    assert ProxyHealthTracker(runtime_config).cooldown_remaining(EXIT_A) == 0


def test_the_egress_reputation_view_sees_the_batch_journal(runtime_config, monkeypatch):
    """The payment side reads the same journal the batch just wrote."""
    from sms_tool.payment import egress_state

    monkeypatch.setattr(batch_runner, "CFG", runtime_config)
    for _ in range(3):
        batch_runner._record_attempt_proxy_outcome(
            EXIT_A, {"success": False, "error": "cf_challenge 403"}, "network", True
        )

    verdict = egress_state.reputation(EXIT_A, runtime_config)

    assert verdict["blocked"] is True
    assert "registration" in verdict["cooling_stores"]


def test_a_worker_thread_rebinds_the_pinned_protocol_backend(monkeypatch):
    """A pool worker that ran a wreq account must not hand that stack to a curl account.

    With the canary at 100 % an unpinned account would draw ``wreq``; a pinned
    account keeps the stack it registered with, and a worker that previously
    held a pin is cleared when the next account carries none.
    """
    monkeypatch.setattr(http_backend, "configured_backend", lambda: "curl_cffi")
    monkeypatch.setattr(http_backend, "configured_canary_percent", lambda: 100)
    http_backend.bind_protocol_backend("")
    wreq_identity = create_registration_identity(EXIT_A, fingerprint_key="firefox144", protocol_backend="wreq")
    curl_identity = create_registration_identity(EXIT_B, fingerprint_key="firefox144", protocol_backend="curl_cffi")
    unpinned = create_registration_identity(EXIT_B, fingerprint_key="firefox144")

    seen: list[str] = []

    def worker(identity):
        bind_account_identity(account_identity({"identity_context": identity}))
        seen.append(http_backend.select_backend()[0])

    try:
        for identity in (wreq_identity, curl_identity, unpinned):
            thread = threading.Thread(target=worker, args=(identity,))
            thread.start()
            thread.join()
    finally:
        http_backend.bind_protocol_backend("")

    assert seen == ["wreq", "curl_cffi", "wreq"]
