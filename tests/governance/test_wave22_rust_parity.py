"""Dual-mode Python vs Rust parity tests for Wave-22 `rust-anything` units.

Covers the 4 Wave-22 additions across `sms-payment-rs`, `sms-kernel-rs`, and `sms-registration-rs`:
- `paypal-proxy-rank-rs` (`sms_payment_rs.paypal_proxy_rank`): `rank_stage_proxies_json`
- `registration-policy-rs` (`sms_kernel_rs.registration_policy`): `dead_end_reason`, `retry_decision_fields`
- `proxy-edge-probe-rs` (`sms_kernel_rs.proxy_edge_probe`): `classify_edge_challenge`
- `batch-proxy-rs` (`sms_registration_rs.batch_proxy`): `_interleave_by_exit_ip`
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from sms_tool.kernel import account_terminal, error_classification
from sms_tool.kernel.failure_registry import (
    ADVICE,
    DEAD_END_MARKERS,
    FAILURE_CLASSES,
    PASSWORD_CLAIMED_MARKER,
    TERMINAL_ERROR_MARKERS,
)
from sms_tool.proxy import edge_probe, stage_health
from sms_tool.registration import batch_runner, policy as registration_policy

ROOT = Path(__file__).resolve().parents[2]


def test_wave22_proxy_edge_deactivated_markers_match_rust_port() -> None:
    rust_port = ROOT / "rust" / "sms-kernel-rs" / "src" / "units" / "proxy_edge_probe" / "port.rs"
    text = rust_port.read_text(encoding="utf-8")
    match = re.search(r"pub const ACCOUNT_DEACTIVATED_MARKERS:\s*\[&str;\s*\d+\]\s*=\s*\[(?P<body>.*?)\];", text, re.S)
    assert match is not None, "ACCOUNT_DEACTIVATED_MARKERS missing from proxy_edge_probe/port.rs"
    rust_markers = tuple(re.findall(r'"([^"]+)"', match.group("body")))
    assert rust_markers == tuple(account_terminal.ACCOUNT_DEACTIVATED_MARKERS)


def test_wave22_paypal_proxy_rank_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if stage_health._NATIVE_RANK_STAGE_PROXIES_JSON is None:
        pytest.skip("sms-payment-rs paypal_proxy_rank not built in this environment")

    now = 1_800_000_000
    checkout_px = "http://acct-region-US-sid-chk00001:secret@gate0.synth.invalid:8000"
    chk_key = stage_health.proxy_key(checkout_px)
    pool = [f"http://user-region-US-sid-s{i:04d}:pw@gate{i % 4}.synth.invalid:8000" for i in range(16)] + [
        "socks5h://rola_12345678-country-us:pw@rola.synth.invalid:2000",
        "gate9.synth.invalid:8080:u9:p9",
        "   ",
    ]
    stages: dict[str, dict[str, dict[str, object]]] = {"checkout": {}, "provider": {}}
    pairs: dict[str, dict[str, object]] = {}
    for idx, px in enumerate(pool):
        if not px.strip():
            continue
        pk = stage_health.proxy_key(px)
        stages["checkout"][pk] = {
            "success": idx % 5,
            "fail": idx % 3,
            "last_success": now - idx * 10,
            "last_fail": (now - 30) if idx % 3 == 2 else (now - 900),
            "zero_ok": idx % 4 != 1,
            "zero_country": "US" if idx % 2 == 0 else "DE",
            "zero_checked_at": now - (120 if idx % 5 != 0 else 3600),
        }
        stages["provider"][pk] = {
            "success": (16 - idx) % 6,
            "fail": 2 if idx == 3 else 0,
            "last_success": now - idx * 7,
            "last_fail": now - 40,
        }
        pairs[f"{chk_key}:{pk}"] = {
            "success": idx % 4,
            "fail": idx % 2,
            "last_success": now - idx * 5,
        }
    state_json = json.dumps({"stages": stages, "pairs": pairs})

    queries = [
        (state_json, "checkout", pool, "US", "", now, 2, 180, 1800),
        (state_json, "checkout", pool, "DE", "", now, 2, 0, 0),
        (state_json, "provider", pool, "US", checkout_px, now, 2, 180, 1800),
        ("{invalid-json", "checkout", pool, "US", "", now, 2, 180, 1800),
    ]
    rust_out = [stage_health.rank_stage_proxies_json(*q) for q in queries]
    monkeypatch.setattr(stage_health, "_NATIVE_RANK_STAGE_PROXIES_JSON", None)
    py_out = [stage_health.rank_stage_proxies_json(*q) for q in queries]
    assert rust_out == py_out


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


def test_wave22_classify_edge_challenge_matches_python_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    if error_classification._NATIVE_CLASSIFY_EDGE_CHALLENGE is None:
        pytest.skip("sms-kernel-rs classify_edge_challenge not built in this environment")

    samples = [
        (200, "Just a moment...", None),
        (403, "", None),
        (403, '{"error":{"code":"account_deactivated"}}', None),
        (403, '{"error":{"code":"account_deatived"}}', None),
        (429, '{"detail":"rate limit"}', None),
        (429, "<title>Just a moment...</title>", {"server": "cloudflare"}),
        (429, "busy", {"cf-mitigated": "challenge"}),
        (429, "busy", [("cf-chl-bypass", "1")]),
    ]
    rust_out = [edge_probe.classify_edge_challenge(code, body, headers) for code, body, headers in samples]
    monkeypatch.setattr(edge_probe, "_NATIVE_CLASSIFY_EDGE_CHALLENGE", None)
    monkeypatch.setattr(error_classification, "_NATIVE_CLASSIFY_EDGE_CHALLENGE", None)
    py_out = [edge_probe.classify_edge_challenge(code, body, headers) for code, body, headers in samples]
    assert rust_out == py_out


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
