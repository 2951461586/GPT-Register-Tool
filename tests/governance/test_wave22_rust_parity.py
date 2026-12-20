"""Dual-mode Python vs Rust parity tests for Wave-22 `rust-anything` units.

Covers the Wave-22 additions across `sms-payment-rs`, `sms-kernel-rs`, and `sms-registration-rs`:
- `registration-policy-rs` (`sms_kernel_rs.registration_policy`): `dead_end_reason`, `retry_decision_fields`
- `batch-proxy-rs` (`sms_registration_rs.batch_proxy`): `_interleave_by_exit_ip`
"""

from __future__ import annotations

import pytest

from sms_tool.kernel.failure_registry import (
    ADVICE,
    DEAD_END_MARKERS,
    FAILURE_CLASSES,
    PASSWORD_CLAIMED_MARKER,
    TERMINAL_ERROR_MARKERS,
)
from sms_tool.registration import batch_runner, policy as registration_policy


def test_wave22_registration_policy_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if registration_policy._NATIVE_RETRY_DECISION_FIELDS is None:
        pytest.skip("sms-kernel-rs registration_policy not built in this environment")

    samples: list[object] = [
        "",
        None,
        "email_otp_send_stuck",
        f"create_account_transport:curl: (28) timed out|{PASSWORD_CLAIMED_MARKER}",
        "registration_internal_error:RuntimeError:Failed to perform, curl: (56) Proxy CONNECT aborted",
        "registration_internal_error:NameError: name 'x' is not defined",
        "browser_profile_submit_timeout",
        "upi_redirect_timeout",
        "plain timeout",
        {"error": "http_429", "refresh": {"error_code": "invalid_grant"}},
    ]
    for cls in FAILURE_CLASSES:
        for marker in cls.markers[:3]:
            samples.append(f"err:{marker}")
    for marker in TERMINAL_ERROR_MARKERS:
        samples.append(f"term:{marker}")
    for marker in DEAD_END_MARKERS:
        samples.append(f"dead:{marker.upper()}")
    for marker in ADVICE:
        samples.append(f"adv:{marker}")

    rust_dead = [registration_policy.dead_end_reason(s) for s in samples]
    rust_decisions = [
        registration_policy.registration_retry_decision(s, failure_class=fc)
        for s in samples
        for fc in ("", "network", "mailbox")
    ]

    monkeypatch.setattr(registration_policy, "_NATIVE_RETRY_DECISION_FIELDS", None)

    py_dead = [registration_policy.dead_end_reason(s) for s in samples]
    py_decisions = [
        registration_policy.registration_retry_decision(s, failure_class=fc)
        for s in samples
        for fc in ("", "network", "mailbox")
    ]
    assert rust_dead == py_dead
    assert rust_decisions == py_decisions


def test_wave22_interleave_by_exit_ip_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if batch_runner._NATIVE_INTERLEAVE_BY_EXIT_IP is None:
        pytest.skip("sms-registration-rs _interleave_by_exit_ip not built in this environment")

    proxies = [f"socks5h://u{i}:p@gate{i % 4}.synth.invalid:2000" for i in range(18)]
    exit_ips = {px: (f"198.51.100.{(i % 3) + 1}" if i % 5 != 0 else "  ") for i, px in enumerate(proxies)}
    cases = [
        (proxies, exit_ips),
        (proxies, {}),
        (proxies[:1], exit_ips),
        (proxies[:5], {px: f"198.51.100.{i}" for i, px in enumerate(proxies[:5])}),
    ]
    rust_out = [batch_runner._interleave_by_exit_ip(p, m) for p, m in cases]
    monkeypatch.setattr(batch_runner, "_NATIVE_INTERLEAVE_BY_EXIT_IP", None)
    py_out = [batch_runner._interleave_by_exit_ip(p, m) for p, m in cases]
    assert rust_out == py_out
