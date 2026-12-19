"""Hosted Checkout ``rv_timestamp`` codec & Stripe.js build-field extractor."""

from __future__ import annotations

import ast
import base64
import binascii
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, unquote

from .native_handles import (
    _NATIVE_DECODE_RV_TIMESTAMP_DICT,
    _NATIVE_ENCODE_RV_TIMESTAMP,
    _NATIVE_EXTRACT_RV_BUILD_FIELDS_DICT,
    _NATIVE_RV_TIMESTAMP_FROM_SCRIPT,
    _NATIVE_SCALAR_TYPES,
)

# ─── Hosted Checkout rv_timestamp codec & JS build-field extractor ────────────

_PRINTABLE_MIN = 32
_PRINTABLE_WIDTH = 95
_XOR_BYTE = 5
_SHIFT = 11
_MAX_OBJECT_SCAN = 8192

_JS_STRING = r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|`(?:\\.|[^`\\])*`'
_JS_IDENTIFIER = r"[A-Za-z_$][A-Za-z0-9_$]*"
_JS_VALUE = rf"(?:{_JS_STRING}|{_JS_IDENTIFIER})"
_JS_COMMENT = r"(?:(?:/\*.*?\*/|//[^\r\n]*)\s*)*"

_RV_FIELD_RE = {
    name: re.compile(rf"(?:[\"']?{name}[\"']?)\s*:\s*{_JS_COMMENT}(?P<value>{_JS_VALUE})", re.DOTALL)
    for name in ("rvTs", "rv", "sv")
}
_JS_ASSIGNMENT_RE = re.compile(
    rf"(?:\b(?:var|let|const)\s+)?(?P<name>{_JS_IDENTIFIER})\s*=\s*{_JS_COMMENT}(?P<value>{_JS_VALUE})",
    re.DOTALL,
)
_RVTS_KEY_RE = re.compile(r"(?:[\"']rvTs[\"']|\brvTs\b)\s*:")


@dataclass(frozen=True)
class RVBuildFields:
    """Three static build constants embedded in a Stripe.js Hosted Checkout bundle."""

    rv_ts: str
    rv: str
    sv: str

    def as_dict(self) -> dict[str, str]:
        return {"rvTs": self.rv_ts, "rv": self.rv, "sv": self.sv}


def _xor5(value: str) -> str:
    return "".join(chr(ord(ch) ^ _XOR_BYTE) for ch in value)


def _shift_printable(value: str, amount: int) -> str:
    out: list[str] = []
    for ch in value:
        code = ord(ch)
        if not _PRINTABLE_MIN <= code < _PRINTABLE_MIN + _PRINTABLE_WIDTH:
            raise ValueError("rv_timestamp contains a non-printable intermediate character")
        out.append(chr((code - _PRINTABLE_MIN + amount) % _PRINTABLE_WIDTH + _PRINTABLE_MIN))
    return "".join(out)


def encode_rv_timestamp(rv_ts: str, rv: str, sv: str) -> str:
    """Encode static Stripe.js build fields into the Hosted Checkout ``rv_timestamp``."""
    if (
        _NATIVE_ENCODE_RV_TIMESTAMP is not None
        and isinstance(rv_ts, _NATIVE_SCALAR_TYPES)
        and isinstance(rv, _NATIVE_SCALAR_TYPES)
        and isinstance(sv, _NATIVE_SCALAR_TYPES)
    ):
        return str(_NATIVE_ENCODE_RV_TIMESTAMP(rv_ts, rv, sv))
    payload = json.dumps(
        {"rvTs": str(rv_ts), "rv": str(rv), "sv": str(sv)},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    padded = payload + (" " * (3 - len(payload) % 3))
    transformed = _xor5(padded).encode("latin1")
    encoded = quote(base64.b64encode(transformed).decode("ascii"), safe="~()*!.'-_")
    return _shift_printable(encoded, _SHIFT)


def _decode_rv_timestamp_dict(value: Any) -> dict[str, str] | None:
    if _NATIVE_DECODE_RV_TIMESTAMP_DICT is not None and isinstance(value, _NATIVE_SCALAR_TYPES):
        res = _NATIVE_DECODE_RV_TIMESTAMP_DICT(value)
        return dict(res) if isinstance(res, dict) else None
    if not isinstance(value, str) or not value:
        return None
    try:
        unshifted = _shift_printable(value, -_SHIFT)
        raw = base64.b64decode(unquote(unshifted), validate=True).decode("latin1")
        payload = _xor5(raw).rstrip(" ")
        decoded = json.loads(payload)
        if not isinstance(decoded, dict):
            return None
        rv_ts = decoded.get("rvTs")
        rv = decoded.get("rv")
        sv = decoded.get("sv")
        if not (isinstance(rv_ts, str) and isinstance(rv, str) and isinstance(sv, str)):
            return None
        return {"rvTs": rv_ts, "rv": rv, "sv": sv}
    except (ValueError, TypeError, UnicodeError, json.JSONDecodeError, binascii.Error):
        return None


def decode_rv_timestamp(value: str) -> RVBuildFields | None:
    """Decode an ``rv_timestamp`` back into :class:`RVBuildFields`, or ``None``."""
    data = _decode_rv_timestamp_dict(value)
    if not data:
        return None
    return RVBuildFields(data["rvTs"], data["rv"], data["sv"])


def _decode_js_string(token: str) -> str | None:
    token = token.strip()
    if not token:
        return None
    try:
        if token.startswith("`") and token.endswith("`"):
            body = token[1:-1]
            if "${" in body:
                return None
            return bytes(body, "utf-8").decode("unicode_escape")
        value = ast.literal_eval(token)
        return value if isinstance(value, str) else None
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return None


def _assignment_values(text: str) -> dict[str, str]:
    assignments: dict[str, str] = {}
    for match in _JS_ASSIGNMENT_RE.finditer(text):
        value = _decode_js_string(match.group("value"))
        if value is not None:
            assignments[match.group("name")] = value
    return assignments


def _resolve_js_value(token: str, assignments: dict[str, str]) -> str | None:
    token = token.strip()
    literal = _decode_js_string(token)
    if literal is not None:
        return literal
    if not re.fullmatch(_JS_IDENTIFIER, token):
        return None
    seen: set[str] = set()
    while re.fullmatch(_JS_IDENTIFIER, token):
        if token in seen or token not in assignments:
            return None
        seen.add(token)
        token = assignments[token]
    return token if token else None


def _object_end(text: str, start: int) -> int | None:
    quote_char: str | None = None
    escaped = False
    depth = 0
    end_limit = min(len(text), start + _MAX_OBJECT_SCAN)
    for pos in range(start, end_limit):
        ch = text[pos]
        if quote_char:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote_char:
                quote_char = None
            continue
        if ch in "\"'`":
            quote_char = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return pos + 1
    return None


def _candidate_objects(text: str) -> list[str]:
    candidates: list[str] = []
    seen_starts: set[int] = set()
    for key_match in _RVTS_KEY_RE.finditer(text):
        start = text.rfind("{", max(0, key_match.start() - _MAX_OBJECT_SCAN), key_match.start())
        if start < 0 or start in seen_starts:
            continue
        seen_starts.add(start)
        end = _object_end(text, start)
        if end is not None:
            candidates.append(text[start:end])
    return candidates


def _extract_rv_build_fields_dict(text: Any) -> dict[str, str] | None:
    if _NATIVE_EXTRACT_RV_BUILD_FIELDS_DICT is not None and isinstance(text, _NATIVE_SCALAR_TYPES):
        res = _NATIVE_EXTRACT_RV_BUILD_FIELDS_DICT(text)
        return dict(res) if isinstance(res, dict) else None
    if not isinstance(text, str) or not text or "rvTs" not in text:
        return None
    assignments: dict[str, str] | None = None
    for candidate in _candidate_objects(text):
        raw_tokens: dict[str, str] = {}
        for name, pattern in _RV_FIELD_RE.items():
            match = pattern.search(candidate)
            if match:
                raw_tokens[name] = match.group("value")
        if len(raw_tokens) != 3:
            continue
        resolved: dict[str, str] = {}
        for name, token in raw_tokens.items():
            literal = _decode_js_string(token)
            if literal is not None:
                resolved[name] = literal
                continue
            if assignments is None:
                assignments = _assignment_values(text)
            val = _resolve_js_value(token, assignments)
            if val is None:
                resolved.clear()
                break
            resolved[name] = val
        if len(resolved) == 3:
            return {"rvTs": resolved["rvTs"], "rv": resolved["rv"], "sv": resolved["sv"]}
    return None


def extract_rv_build_fields(text: str) -> RVBuildFields | None:
    """Statically extract ``rvTs``, ``rv`` and ``sv`` from Stripe HTML/JS text."""
    data = _extract_rv_build_fields_dict(text)
    if not data:
        return None
    return RVBuildFields(data["rvTs"], data["rv"], data["sv"])


def rv_timestamp_from_script(text: str) -> str | None:
    """Extract build fields from supplied HTML/JS text and encode ``rv_timestamp``."""
    if _NATIVE_RV_TIMESTAMP_FROM_SCRIPT is not None and isinstance(text, _NATIVE_SCALAR_TYPES):
        res = _NATIVE_RV_TIMESTAMP_FROM_SCRIPT(text)
        return str(res) if isinstance(res, str) else None
    fields = extract_rv_build_fields(text)
    return encode_rv_timestamp(fields.rv_ts, fields.rv, fields.sv) if fields else None
