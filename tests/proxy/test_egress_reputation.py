"""Cross-ledger exit reputation is a read-only join, not a file merge.

The four egress state stores key rows differently, so an operator (or the
payment planner) could not see that the exit it was about to use is already
cooling on the registration ledger. ``egress_state.reputation`` asks every store
about the same proxy string and reports the union.
"""

from __future__ import annotations

from sms_tool.payment import egress_state
from sms_tool.proxy.health import ProxyHealthTracker

PROXY = "http://user-region-us:secret@gateway.example.com:8000"


def test_a_registration_cooldown_shows_up_on_the_payment_side(tmp_path):
    cfg = {"runtime": {"directory": str(tmp_path)}}
    # No explicit path: the tracker and ``reputation`` must resolve the same
    # re-rooted runtime file (tests/conftest.py re-roots ``paths.runtime_dir``).
    tracker = ProxyHealthTracker(cfg)
    for _ in range(3):
        tracker.record(PROXY, ok=False, error="cf_challenge")

    verdict = egress_state.reputation(PROXY, cfg)

    assert verdict["blocked"] is True
    assert verdict["cooling_stores"] == ["registration"]
    assert verdict["stores"]["registration"]["cooling_seconds"] > 0
    assert verdict["stores"]["upi_exit_health"]["blocked"] is False


def test_the_report_never_contains_the_proxy_credentials(tmp_path):
    verdict = egress_state.reputation(PROXY, {"runtime": {"directory": str(tmp_path)}})

    assert "secret" not in str(verdict)
    assert "user-region-us" not in str(verdict)


def test_an_unknown_exit_is_reported_clear(tmp_path):
    verdict = egress_state.reputation(
        "http://user-region-jp:secret@other-gateway.example.com:9000",
        {"runtime": {"directory": str(tmp_path)}},
    )

    assert verdict["blocked"] is False
    assert verdict["cooling_stores"] == []
