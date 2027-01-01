"""Proxy health cooldown must match the failure evidence.

The old rule put every failure on the same fixed 120 s cooldown: a bad
credential (407) and a transient timeout waited identically, and a proxy that
kept failing re-tried forever at 120 s while its ranking stayed permanently
last (no recovery path short of a lucky success). These tests pin the tiered,
streak-doubling cooldown and the reset-on-success half-open behaviour.
"""

from __future__ import annotations

from sms_tool.proxy.health import ProxyHealthTracker, cooldown_seconds_for


PROXY = "http://user:pass@gateway.example.com:8000"


def test_tiers_separate_credential_challenge_and_transport():
    assert cooldown_seconds_for("407 Proxy Authentication Required", 3) == 1800.0
    assert cooldown_seconds_for("Error: net::ERR_INVALID_AUTH_CREDENTIALS", 3) == 1800.0
    assert cooldown_seconds_for("http_429", 3) == 600.0
    assert cooldown_seconds_for("cf_challenge", 3) == 600.0
    assert cooldown_seconds_for("CurlError(28) Connection timed out", 3) == 60.0
    assert cooldown_seconds_for("", 3) == 120.0


def test_consecutive_failures_double_the_cooldown_up_to_the_cap():
    first = cooldown_seconds_for("http_429", 3)
    assert cooldown_seconds_for("http_429", 4) == 2 * first
    assert cooldown_seconds_for("http_429", 30) == 1800.0


def test_the_first_two_failures_never_extend_the_base():
    assert cooldown_seconds_for("http_429", 1) == 600.0
    assert cooldown_seconds_for("http_429", 2) == 600.0


def test_third_consecutive_failure_arms_the_tier_cooldown(tmp_path):
    tracker = ProxyHealthTracker({}, path=tmp_path / "health.json")
    tracker.record(PROXY, ok=False, error="407 Proxy Authentication Required")
    tracker.record(PROXY, ok=False, error="407 Proxy Authentication Required")
    row = next(iter(tracker._read().values()))
    assert row.get("cooldown_until", 0) == 0

    tracker.record(PROXY, ok=False, error="407 Proxy Authentication Required")
    row = next(iter(tracker._read().values()))
    assert round(row["cooldown_until"] - row["updated_at"]) == 1800
    assert row["fail_streak"] == 3


def test_success_resets_the_streak_and_the_cooldown(tmp_path):
    tracker = ProxyHealthTracker({}, path=tmp_path / "health.json")
    for _ in range(4):
        tracker.record(PROXY, ok=False, error="cf_challenge")

    tracker.record(PROXY, ok=True)

    row = next(iter(tracker._read().values()))
    assert row["cooldown_until"] == 0
    assert row["fail_streak"] == 0


def test_one_session_cooldown_does_not_freeze_its_siblings_on_the_gateway(tmp_path):
    """The cooldown belongs to the exit that failed, not the shared host:port."""
    tracker = ProxyHealthTracker({}, path=tmp_path / "health.json")
    sibling_a = "http://user-sid-aaa:secret@gateway.example.com:8000"
    sibling_b = "http://user-sid-bbb:secret@gateway.example.com:8000"
    for _ in range(3):
        tracker.record(sibling_a, ok=False, error="cf_challenge 403")

    assert tracker.cooldown_remaining(sibling_a) > 0
    assert tracker.cooldown_remaining(sibling_b) == 0
    assert tracker.rank([sibling_a, sibling_b])[0] == sibling_b


def test_the_gateway_row_still_carries_the_counters(tmp_path):
    """A brand-new session on a known-bad gateway inherits the record, just not the cooldown."""
    tracker = ProxyHealthTracker({}, path=tmp_path / "health.json")
    for _ in range(3):
        tracker.record("http://user-sid-aaa:secret@gateway.example.com:8000", ok=False, error="cf_challenge 403")

    data = tracker._read()
    endpoint_row = data["gateway.example.com:8000"]
    assert endpoint_row["failure"] == 3
    assert endpoint_row["cooldown_until"] == 0
