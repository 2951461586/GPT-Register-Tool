"""Dual-mode Python vs Rust parity tests for the Wave-24 `rust-anything` PyO3 unit.

Covers `proxy-routing-rs` (`sms_kernel_rs.proxy_routing`): `parse_lane_proxy_pool`,
`canonical_lane_pool`, `canonical_payment_pools`, `proxy_pool_for`,
`legacy_mailbox_proxy_candidates`.

Every recorded case in the crate's `cases.jsonl` is replayed against the
native submodule and the pure-Python fallback and must match the recorded
`ok` value.

The other Wave-24 unit, `browser-fingerprint-validate-rs`, was **retired on
2026-12-20**: its recorded speedup was 0.5x (PyO3 crossing + ``list[str]``
return cost more than the pure-Python validation), so
``validate_browser_profile`` is Python-only again (pinned by
``tests/registration/test_browser_fingerprint_pool.py``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest

from sms_tool.proxy import routing

ROOT = Path(__file__).resolve().parents[2]

PROXY_ROUTING_FNS = (
    "parse_lane_proxy_pool",
    "canonical_lane_pool",
    "canonical_payment_pools",
    "proxy_pool_for",
    "legacy_mailbox_proxy_candidates",
)
PROXY_ROUTING_HANDLES = (
    "_NATIVE_PARSE_LANE_PROXY_POOL",
    "_NATIVE_CANONICAL_LANE_POOL",
    "_NATIVE_CANONICAL_PAYMENT_POOLS",
    "_NATIVE_PROXY_POOL_FOR",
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


def _decode_sentinels(value: Any) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$undefined"}:
            return None
        if set(value) == {"$int"}:
            return int(str(value["$int"]))
        if set(value) == {"$tuple"} and isinstance(value["$tuple"], list):
            return tuple(_decode_sentinels(item) for item in value["$tuple"])
        return {key: _decode_sentinels(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_decode_sentinels(item) for item in value]
    return value


def _invocation(record: dict[str, Any]) -> tuple[list[Any], dict[str, Any]]:
    args = cast(object, record.get("args"))
    kwargs = cast(object, record.get("kwargs"))
    return (
        cast(list[Any], _decode_sentinels(args)) if isinstance(args, list) else [],
        cast(dict[str, Any], _decode_sentinels(kwargs)) if isinstance(kwargs, dict) else {},
    )


def test_wave24_proxy_routing_matches_recorded_cases_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _require_native(routing._NATIVE_PROXY_ROUTING, "sms_kernel_rs.proxy_routing")
    for handle in PROXY_ROUTING_HANDLES:
        _require_native(getattr(routing, handle), handle)

    cases = _recorded_cases("sms-kernel-rs", PROXY_ROUTING_FNS)
    assert cases, "expected recorded Wave-24 proxy_routing cases"

    def _check(cases_iter: list[dict[str, Any]], label: str) -> None:
        for record in cases_iter:
            fn = str(record["fn"])
            args, kwargs = _invocation(record)
            if "error" in record:
                expected = str(record["error"]).split(":", 1)[0]
                with pytest.raises(Exception) as exc_info:
                    getattr(routing, fn)(*args, **kwargs)
                assert type(exc_info.value).__name__ == expected, f"{label} error class mismatch for {fn}({args!r})"
            else:
                got = _decode_sentinels(getattr(routing, fn)(*args, **kwargs))
                assert got == _decode_sentinels(record["ok"]), f"{label} parity mismatch for {fn}({args!r}, {kwargs!r})"

    _check(cases, "native")

    for handle in PROXY_ROUTING_HANDLES:
        monkeypatch.setattr(routing, handle, None)
    _check(cases, "fallback")
