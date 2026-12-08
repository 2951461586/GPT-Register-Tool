"""Parity pin between `sms_tool/kernel/failure_registry.py` and `rust/error-classification-rs/markers.json`."""

from __future__ import annotations

import json
from pathlib import Path

from sms_tool.kernel.failure_registry import (
    ADVICE,
    DEAD_END_MARKERS,
    FAILURE_CLASSES,
    RETRYABLE_CLASSES,
    TERMINAL_ERROR_MARKERS,
)

ROOT = Path(__file__).resolve().parents[2]
MARKERS_JSON = ROOT / "rust" / "sms-kernel-rs" / "src" / "units" / "error_classification" / "markers.json"


def test_failure_classes_and_terminal_markers_match_rust_port() -> None:
    payload = json.loads(MARKERS_JSON.read_text(encoding="utf-8"))
    rust_classes = [(entry["code"], tuple(entry["markers"])) for entry in payload["classes"]]
    py_classes = [(cls.code, tuple(cls.markers)) for cls in FAILURE_CLASSES]
    assert rust_classes == py_classes, f"FAILURE_CLASSES drifted between Python and {MARKERS_JSON}"

    rust_terminal = tuple(payload["terminal_markers"])
    assert rust_terminal == tuple(TERMINAL_ERROR_MARKERS), (
        f"TERMINAL_ERROR_MARKERS drifted between Python and {MARKERS_JSON}"
    )

    assert payload["retryable_classes"] == sorted(RETRYABLE_CLASSES), (
        f"RETRYABLE_CLASSES drifted between Python and {MARKERS_JSON}"
    )
    assert tuple(payload["dead_end_markers"]) == tuple(DEAD_END_MARKERS), (
        f"DEAD_END_MARKERS drifted between Python and {MARKERS_JSON}"
    )
    rust_advice = [(entry["code"], entry["text"]) for entry in payload["advice"]]
    assert rust_advice == list(ADVICE.items()), f"ADVICE drifted between Python and {MARKERS_JSON}"
