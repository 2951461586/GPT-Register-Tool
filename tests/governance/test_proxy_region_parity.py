"""Pins the desktop's proxy-region inference to the backend's (Rule 13).

``sms_tool/proxy/entry.py::infer_region`` is the single authority for reading a
country out of a proxy credential, and ``infer_proxy_country`` wraps it for every
supported proxy form.  Rule 13's gate greps ``sms_tool/`` for the definition, so a
second copy in C# escapes it -- and one existed: ``PaymentProxyRegionPlanner``
carried two of the four patterns and read only the username, so a Kookeey
``...-us-sess-1h`` credential that the backend infers as ``US`` landed in the
desktop's "未知" bucket (and therefore in the pool sent to the backend whenever a
country filter was active).

The check is behavioural, not textual: the four C# regex literals and the order
``InferProxyRegion`` applies them are extracted from the source, replayed in
Python, and compared against the backend on a sample table.  Rewriting a pattern
without changing its meaning stays green; dropping or reordering one does not.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CS_SOURCE = ROOT / "SmsWorkbench" / "Services" / "PaymentProxyRegionPlanner.cs"

_FIELD_RE = re.compile(
    r"static\s+readonly\s+Regex\s+(?P<name>\w+)\s*=\s*new\(@\"(?P<pattern>[^\"]*)\",\s*(?P<flags>[^;]*)\);",
    re.DOTALL,
)
_MATCH_CALL_RE = re.compile(r"(?P<name>\w+)\.Match\(")

#: Every supported credential shape the backend can infer a region from.
SAMPLES = (
    "http://user_custom_zone_US:pass@1.2.3.4:8080",
    "http://user_region-jp:pass@5.6.7.8:8080",
    "http://acct-country-TW-sess-9@1.2.3.4:8080",
    "http://acct:abc123-us-sess1-1h@1.2.3.4:8080",
    "http://user123-de@1.2.3.4:8080",
    "1.2.3.4:8080:user_custom_zone_DE:pass",
    "1.2.3.4:8080:user:abc123-gb-sess1-1h",
    "http://plainuser:pass@9.9.9.9:8080",
    "",
)


def parse_patterns(source: str) -> dict[str, tuple[str, bool]]:
    """``{field name: (pattern, ignore_case)}`` for every Regex field in the class."""
    return {
        match.group("name"): (match.group("pattern"), "IgnoreCase" in match.group("flags"))
        for match in _FIELD_RE.finditer(source)
    }


def parse_match_order(source: str) -> list[str]:
    """The Regex fields ``InferProxyRegion`` applies, in the order it applies them."""
    body = source.split("public static string InferProxyRegion", 1)[1].split("\n        }", 1)[0]
    seen: list[str] = []
    for match in _MATCH_CALL_RE.finditer(body):
        name = match.group("name")
        if name not in seen:
            seen.append(name)
    return seen


def _csharp_credentials(text: str) -> tuple[str, str]:
    """Mirror of ``InferProxyRegion``'s own credential split (not the backend's)."""
    text = (text or "").strip()
    username = password = ""
    at = text.find("@")
    if at >= 0:
        auth = text[:at]
        sep = auth.find("://")
        if sep >= 0:
            auth = auth[sep + 3 :]
        colon = auth.find(":")
        username = auth[:colon] if colon >= 0 else auth
        password = auth[colon + 1 :] if colon >= 0 else ""
    else:
        parts = text.split(":")
        if len(parts) >= 4:
            username, password = parts[2], parts[3]
    return username, password


def csharp_region(proxy: str, patterns: dict[str, tuple[str, bool]], order: list[str]) -> str:
    username, password = _csharp_credentials(proxy)
    for name in order:
        pattern, ignore_case = patterns[name]
        # Kookeey's pattern is the only one the backend applies to the password.
        subject = password if "Password" in name else username
        match = re.search(pattern, subject, re.IGNORECASE if ignore_case else 0)
        if match:
            return match.group(1).upper()
    return ""


def _assert_parity(patterns: dict[str, tuple[str, bool]], order: list[str]) -> None:
    from sms_tool.proxy.entry import infer_proxy_country

    mismatches = [
        (sample, infer_proxy_country(sample), csharp_region(sample, patterns, order))
        for sample in SAMPLES
        if infer_proxy_country(sample) != csharp_region(sample, patterns, order)
    ]
    assert mismatches == [], (
        "PaymentProxyRegionPlanner.InferProxyRegion disagrees with "
        "sms_tool.proxy.entry.infer_proxy_country; the desktop would bucket a proxy "
        f"under a different region than the backend infers: {mismatches}"
    )


def test_csharp_region_inference_matches_the_backend():
    source = CS_SOURCE.read_text(encoding="utf-8")
    patterns = parse_patterns(source)
    order = parse_match_order(source)

    assert set(patterns) == {
        "UserRegionPattern",
        "CustomZonePattern",
        "KookeeyPasswordPattern",
        "UserTailPattern",
    }, f"unexpected Regex fields in PaymentProxyRegionPlanner.cs: {sorted(patterns)}"
    assert order == [
        "UserRegionPattern",
        "CustomZonePattern",
        "KookeeyPasswordPattern",
        "UserTailPattern",
    ], f"InferProxyRegion applies the patterns out of order: {order}"

    _assert_parity(patterns, order)


def test_parity_checker_detects_a_dropped_pattern():
    # Guard the guard: without the password pattern a Kookeey credential infers "".
    source = CS_SOURCE.read_text(encoding="utf-8")
    patterns = parse_patterns(source)
    order = [name for name in parse_match_order(source) if name != "KookeeyPasswordPattern"]

    try:
        _assert_parity(patterns, order)
    except AssertionError:
        return
    raise AssertionError("the parity check passed with a pattern removed -- it reads nothing")
