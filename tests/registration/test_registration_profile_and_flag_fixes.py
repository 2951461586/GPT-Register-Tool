"""Regressions for Batch 1/2 registration gate, profile and flag fixes."""

from __future__ import annotations

from unittest.mock import patch

from sms_tool.registration import batch_helpers, batch_runner, outcome
from sms_tool.registration.pulse import PulseConfig
from sms_tool.registration_drivers.external_sessions.profiles import _inject_browser_profile


def test_roxy_profile_injection_does_not_disable_delete_after_run():
    cfg = {"registration": {"drivers": {"roxy": {"workspace_id": "7"}}}}
    out = _inject_browser_profile(cfg, "roxy", {"profile_id": "a@example.com"})
    assert "delete_profile_after_run" not in out["registration"]["drivers"]["roxy"]
    # Explicit operator opt-out is still respected.
    off = {"registration": {"drivers": {"roxy": {"delete_profile_after_run": False}}}}
    assert (
        _inject_browser_profile(off, "roxy", {"profile_id": "x"})["registration"]["drivers"]["roxy"][
            "delete_profile_after_run"
        ]
        is False
    )


def test_local_drivers_use_ephemeral_profiles_by_default():
    cfg = {"registration": {"drivers": {}}}
    for driver in ("camoucat", "cloak", "playwright"):
        out = _inject_browser_profile(cfg, driver, {"profile_id": "a@example.com"})
        assert out is cfg
        assert "user_data_dir" not in out["registration"]["drivers"]

    explicit = {"registration": {"drivers": {"playwright": {"user_data_dir": "D:/keep"}}}}
    out = _inject_browser_profile(explicit, "playwright", {"profile_id": "a@example.com"})
    assert out["registration"]["drivers"]["playwright"]["user_data_dir"] == "D:/keep"


def test_persist_profile_per_account_opt_in_keeps_profile_dir(tmp_path):
    cfg = {
        "runtime": {"directory": str(tmp_path)},
        "registration": {"drivers": {"camoucat": {"persist_profile_per_account": True}}},
    }
    out = _inject_browser_profile(cfg, "camoucat", {"profile_id": "a@example.com"})
    assert out["registration"]["drivers"]["camoucat"]["user_data_dir"].endswith("a_example.com")


def test_flags_accept_off_and_false_strings():
    pulse = PulseConfig.from_config({"registration": {"pulse": {"enabled": "off", "canary_enabled": "false"}}})
    assert pulse.enabled is False
    assert pulse.canary_enabled is False

    _, breaker = batch_helpers._resolve_batch_workers_and_breaker(
        {"batch_circuit_breaker_enabled": "off"},
        registration_driver="protocol",
        workers=2,
        count=2,
    )
    assert breaker.enabled is False

    boxes = [type("MB", (), {"email": f"{i}@x.test"})() for i in range(2)]
    with patch.object(
        batch_runner,
        "CFG",
        {"registration": {"skip_registered_mailboxes": "off"}},
    ):
        # With skip off, mailbox DB lookup is never called.
        with patch.object(batch_runner, "get_account_records", side_effect=AssertionError("unexpected DB read")):
            kept, dropped, conflicts = batch_runner._drop_already_registered(boxes)
    assert kept == boxes and dropped == [] and conflicts == []


def test_at_stability_probe_delay_zero_is_honoured():
    calls = []
    sleeps = []
    probes = [iter([{"status_code": 200}, {"status_code": 200}])]
    next_probe = probes[0]

    def probe_fn(*_a, **_kw):
        calls.append(1)
        return next(next_probe)

    result = outcome._probe_registration_access_token(
        "at",
        {},
        proxy=None,
        cfg={"registration": {"at_stability_probe_count": 2, "at_stability_probe_delay_seconds": 0}},
        probe_fn=probe_fn,
        stage_fn=lambda *_a, **_kw: None,
        sleep_fn=lambda s: sleeps.append(s),
    )
    assert len(calls) == 2
    assert sleeps == []
    assert result["stability_window_seconds"] == 0.0
