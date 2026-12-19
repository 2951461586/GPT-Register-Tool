"""The external paylink server's facts live in one place.

``DEFAULT_EXTRACT_SERVER_ENDPOINT`` (``/api/v1/extract``) is restated in
``config.example.json`` and in five desktop literals.  No gate compared the
copies -- the config-key ratchet only checks that a *key* is legal inside
``registration`` / ``email_registration``, and ``protocol_payments`` is not in
its tracked sections at all.  So the same accident ``test_sentinel_version_pin``
guards against already holds here: bump the Python default and the desktop keeps
calling the old path, which every compatible server answers 404.

The scan is the reverse direction too: it asserts the copies were actually
found, because a scan that matches nothing passes forever.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from sms_tool.pay_link.extract_server import (
    DEFAULT_EXTRACT_SERVER_ENDPOINT,
    DEFAULT_EXTRACT_SERVER_TIMEOUT_SECONDS,
    DEFAULT_EXTRACT_SERVER_WORKERS,
)
from sms_tool.pay_link.seashore import (
    DEFAULT_SEASHORE_API_BASE,
    DEFAULT_SEASHORE_POLL_INTERVAL_SECONDS,
    DEFAULT_SEASHORE_TIMEOUT_SECONDS,
    DEFAULT_SEASHORE_WAIT_SECONDS,
)

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "config.example.json"

#: Any leading-slash path literal that names an extract endpoint.
ENDPOINT_LITERAL = re.compile(r'"(/[A-Za-z0-9_./-]*extract[A-Za-z0-9_./-]*)"')

#: Config keys ``resolve_extract_server_config`` reads (plus the template-only
#: switches it documents); a typo in either copy would silently fall back to a
#: default, so the key set is pinned rather than just the ones we read here.
SECTION_KEYS = frozenset(
    {
        "enabled",
        "mode",
        "api_base",
        "cdk",
        "endpoint",
        "default_type",
        "workers",
        "timeout_seconds",
        "methods",
        "pass_proxy",
        "verify_tls",
    }
)


def _section() -> dict:
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8-sig"))
    section = raw.get("protocol_payments", {}).get("extract_link_server")
    assert isinstance(section, dict), "config.example.json lost protocol_payments.extract_link_server"
    return section


def _seashore_section() -> dict:
    raw = json.loads(EXAMPLE.read_text(encoding="utf-8-sig"))
    section = raw.get("protocol_payments", {}).get("seashore_server")
    assert isinstance(section, dict), "config.example.json lost protocol_payments.seashore_server"
    return section


def test_seashore_example_defaults_match_the_python_constants() -> None:
    section = _seashore_section()
    assert set(section) == {
        "enabled",
        "api_base",
        "cdk",
        "turnstile_token",
        "methods",
        "timeout_seconds",
        "wait_seconds",
        "poll_interval_seconds",
    }
    assert section["enabled"] is False
    assert section["api_base"] == DEFAULT_SEASHORE_API_BASE
    assert section["cdk"] == ""
    assert section["timeout_seconds"] == DEFAULT_SEASHORE_TIMEOUT_SECONDS
    assert section["wait_seconds"] == DEFAULT_SEASHORE_WAIT_SECONDS
    assert section["poll_interval_seconds"] == DEFAULT_SEASHORE_POLL_INTERVAL_SECONDS
    assert section["methods"] == ["upi"]


def _desktop_endpoint_literals() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for path in sorted((ROOT / "SmsWorkbench").rglob("*.cs")):
        for match in ENDPOINT_LITERAL.finditer(path.read_text(encoding="utf-8", errors="replace")):
            found.setdefault(path.relative_to(ROOT).as_posix(), []).append(match.group(1))
    return found


def test_example_config_matches_the_python_defaults() -> None:
    section = _section()
    assert section["endpoint"] == DEFAULT_EXTRACT_SERVER_ENDPOINT
    assert section["timeout_seconds"] == DEFAULT_EXTRACT_SERVER_TIMEOUT_SECONDS
    assert section["workers"] == DEFAULT_EXTRACT_SERVER_WORKERS
    assert isinstance(section["timeout_seconds"], int)
    assert isinstance(section["workers"], int)


def test_example_config_carries_exactly_the_known_keys() -> None:
    assert set(_section()) == SECTION_KEYS


def test_every_desktop_endpoint_literal_is_the_python_default() -> None:
    literals = _desktop_endpoint_literals()
    # Guard against a scan that matches nothing: the desktop restates the path
    # in the settings catalog, the batch models, the batch service and the view model.
    assert len(literals) >= 4, f"expected the known desktop copies, found {sorted(literals)}"
    drifted = {
        path: [value for value in values if value != DEFAULT_EXTRACT_SERVER_ENDPOINT]
        for path, values in literals.items()
        if any(value != DEFAULT_EXTRACT_SERVER_ENDPOINT for value in values)
    }
    assert not drifted, f"desktop literals drifted from {DEFAULT_EXTRACT_SERVER_ENDPOINT}: {drifted}"
