"""Dual-mode Python vs Rust parity tests for Wave-24 `rust-anything` PyO3 units.

Covers both Wave-24 additions:
1. `proxy-routing-rs` (`sms_kernel_rs.proxy_routing`): `parse_lane_proxy_pool`,
   `canonical_lane_pool`, `canonical_payment_pools`, `proxy_pool_for`,
   `proxy_affinity`, `_endpoint_matches`, `legacy_mailbox_proxy_candidates`
2. `browser-fingerprint-validate-rs` (`sms_registration_rs.browser_fingerprint_validate`):
   `validate_browser_profile`

Every recorded case in the crates' `cases.jsonl` is replayed against the
native submodule and the pure-Python fallback and must match the recorded
`ok` value.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from sms_tool.browser import fingerprint_pool
from sms_tool.proxy import routing

ROOT = Path(__file__).resolve().parents[2]

PROXY_ROUTING_FNS = (
    "parse_lane_proxy_pool",
    "canonical_lane_pool",
    "canonical_payment_pools",
    "proxy_pool_for",
    "proxy_affinity",
    "_endpoint_matches",
    "legacy_mailbox_proxy_candidates",
)
PROXY_ROUTING_HANDLES = (
    "_NATIVE_PARSE_LANE_PROXY_POOL",
    "_NATIVE_CANONICAL_LANE_POOL",
    "_NATIVE_CANONICAL_PAYMENT_POOLS",
    "_NATIVE_PROXY_POOL_FOR",
    "_NATIVE_PROXY_AFFINITY",
    "_NATIVE_ENDPOINT_MATCHES",
    "_NATIVE_LEGACY_MAILBOX_PROXY_CANDIDATES",
)


def _require_native(obj: object, label: str) -> None:
    if obj is None:
        pytest.skip(f"{label} native extension not built")


def _recorded_cases(crate: str, fns: tuple[str, ...]) -> list[dict[str, Any]]:
    cases_path = ROOT / "rust" / crate / "cases.jsonl"
    rows: list[dict[str, Any]] = []
    for line in cases_path.read_text(encoding="utf-8").split("\n"):
        if not line.strip():
            continue
        record = json.loads(line)
        if record.get("fn") in fns:
            rows.append(record)
    return rows


def _invocation(record: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    args = cast(object, record.get("args"))
    kwargs = cast(object, record.get("kwargs"))
    return (
        cast(list[Any], args) if isinstance(args, list) else [],
        cast(dict[str, Any], kwargs) if isinstance(kwargs, dict) else {},
    )


def test_wave24_proxy_routing_matches_recorded_cases_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_native(routing._NATIVE_PROXY_ROUTING, "sms_kernel_rs.proxy_routing")
    for handle in PROXY_ROUTING_HANDLES:
        _require_native(getattr(routing, handle), handle)

    cases = _recorded_cases("sms-kernel-rs", PROXY_ROUTING_FNS)
    assert cases, "expected recorded Wave-24 proxy_routing cases"
    native = routing._NATIVE_PROXY_ROUTING
    assert native is not None

    for record in cases:
        fn = str(record["fn"])
        args, kwargs = _invocation(record)
        got = getattr(native, fn)(*args, **kwargs)
        assert got == record["ok"], f"native parity mismatch for {fn}({args!r}, {kwargs!r})"

    for handle in PROXY_ROUTING_HANDLES:
        monkeypatch.setattr(routing, handle, None)

    for record in cases:
        fn = str(record["fn"])
        args, kwargs = _invocation(record)
        got = getattr(routing, fn)(*args, **kwargs)
        assert got == record["ok"], f"fallback parity mismatch for {fn}({args!r}, {kwargs!r})"


def test_wave24_browser_fingerprint_validate_matches_recorded_cases_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_native(
        fingerprint_pool._NATIVE_VALIDATE_BROWSER_PROFILE,
        "sms_registration_rs.browser_fingerprint_validate",
    )
    cases = _recorded_cases("sms-registration-rs", ("validate_browser_profile",))
    assert cases, "expected recorded Wave-24 validate_browser_profile cases"

    for record in cases:
        args, _ = _invocation(record)
        got = fingerprint_pool.validate_browser_profile(*args)
        assert got == record["ok"], f"native parity mismatch for validate_browser_profile({args!r})"

    monkeypatch.setattr(fingerprint_pool, "_NATIVE_VALIDATE_BROWSER_PROFILE", None)
    for record in cases:
        args, _ = _invocation(record)
        got = fingerprint_pool.validate_browser_profile(*args)
        assert got == record["ok"], f"fallback parity mismatch for validate_browser_profile({args!r})"

    assert fingerprint_pool.validate_browser_profile("not-a-mapping") == ["profile must be a mapping, got str"]
