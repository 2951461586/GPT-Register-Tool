"""The one owner of ``Cookie`` header string parsing.

Why this module exists
----------------------
Three pure-Python copies of "read the NextAuth session token out of a Cookie
header" had drifted apart:

* ``session/builder.py::_session_token_from_cookie_header`` -- chunk-aware
  (``.0`` / ``.1``), both cookie-name prefixes;
* ``session/refresh.py::_has_session_cookie`` -- presence only;
* ``payment/upi_identity.py::{cookie_pairs, session_token_from_cookie,
  with_cookie}`` -- chunk-aware but knew only the ``__Secure-`` prefix, and
  re-parsed the header for every lookup.

``session/builder`` and ``session/refresh`` keep their Rust fast path
(``session_builder`` / ``session_refresh_parse`` units); this module is the
pure-Python fallback and the shape used by everything else, so the chunking
and prefix rules can no longer disagree per caller.

Leaf: imports only ``kernel.native_loader`` (same directory) so any layer may
use it; the cookie parsing fast path is the ``cookie-header-rs`` Rust unit with
the pure-Python bodies below as the fallback.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .native_loader import NATIVE_SCALAR_TYPES as _NATIVE_SCALAR_TYPES, load_native_module

_NATIVE_COOKIE_HEADER = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.cookie_header", "RUST_ANYTHING_UNIT_COOKIE_HEADER"
)
_NATIVE_SESSION_TOKEN = getattr(_NATIVE_COOKIE_HEADER, "session_token_from_cookie", None)


def _json_shape(value: Any) -> bool:
    """True for the JSON-shaped inputs the native bridge can convert."""
    return value is None or isinstance(value, (_NATIVE_SCALAR_TYPES, list, tuple, dict))


#: Cookie names that carry the NextAuth session token. The unprefixed spelling
#: appears on non-``https`` dev origins.
SESSION_COOKIE_PREFIXES: tuple[str, ...] = ("__Secure-next-auth.session-token", "next-auth.session-token")


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def cookie_pairs(value: Any) -> list[tuple[str, str]]:
    """Normalise a cookie header string **or** mapping into ``(name, value)``.

    A ``requests``/``curl_cffi`` cookie jar is a mapping, an account payload
    stores a header string, and a list of name/value mappings also reaches this
    from parsed session JSON, so every shape is accepted as-is.
    """
    if value is None:
        return []
    if isinstance(value, Mapping):
        pairs: list[tuple[str, str]] = []
        for key, item in value.items():
            name = _text(key)
            if name:
                pairs.append((name, _text(item)))
        return pairs
    if isinstance(value, (list, tuple)):
        collected: list[tuple[str, str]] = []
        for item in value:
            if isinstance(item, Mapping):
                name = _text(item.get("name"))
                if name:
                    collected.append((name, _text(item.get("value"))))
            else:
                collected.extend(cookie_pairs(item))
        return collected
    pairs = []
    for part in _text(value).split(";"):
        name, _sep, cookie_value = part.partition("=")
        name = name.strip()
        if name:
            pairs.append((name, cookie_value.strip().strip('"')))
    return pairs


def cookie_value(value: Any, name: str) -> str:
    """Return one cookie's value from a header string or mapping (``""`` if absent)."""
    wanted = _text(name).lower()
    if not wanted:
        return ""
    for key, item in cookie_pairs(value):
        if key.lower() == wanted:
            return item
    return ""


def cookie_header_text(value: Any) -> str:
    """Serialise either cookie shape back to a ``; ``-joined header."""
    return "; ".join(f"{name}={item}" for name, item in cookie_pairs(value) if name)


def with_cookie(value: Any, name: str, replacement: str) -> str:
    """Return a header with ``name`` set to ``replacement``, keeping the rest.

    Order is preserved and an existing entry is replaced in place, so the
    resulting header reads like the account's own rather than a rebuilt one.
    """
    wanted = _text(name)
    new_value = _text(replacement)
    if not wanted or not new_value:
        return cookie_header_text(value)
    lowered = wanted.lower()
    out: list[tuple[str, str]] = []
    replaced = False
    for key, item in cookie_pairs(value):
        if key.lower() == lowered:
            if not replaced:
                out.append((key, new_value))
                replaced = True
            continue
        out.append((key, item))
    if not replaced:
        out.append((wanted, new_value))
    return "; ".join(f"{key}={item}" for key, item in out)


def session_token_from_cookie(value: Any) -> str:
    """Read the ChatGPT session token from a cookie header, chunk-aware.

    next-auth splits a >4096-byte session token into
    ``__Secure-next-auth.session-token.0`` / ``.1`` / ... (measured on real
    accounts: two chunks).  Matching only the unchunked name finds nothing and
    makes the caller believe it has no session at all, so the parts are joined
    in numeric order.

    Single pass, first exact match wins: the ``session_builder`` Rust unit is
    the fast path and parity with it is pinned by
    ``tests/governance/test_wave9_rust_parity.py``.
    """
    if _NATIVE_SESSION_TOKEN is not None and _json_shape(value):
        try:
            return str(_NATIVE_SESSION_TOKEN(value))
        except (TypeError, ValueError):
            pass
    chunks: dict[int, str] = {}
    for item in str(value if isinstance(value, str) else cookie_header_text(value)).split(";"):
        name, sep, cookie_value = item.partition("=")
        if not sep or not cookie_value:
            continue
        name = name.strip()
        for prefix in SESSION_COOKIE_PREFIXES:
            if name == prefix:
                return cookie_value
            if name.startswith(prefix + "."):
                index = name[len(prefix) + 1 :]
                if index.isdigit():
                    chunks[int(index)] = cookie_value
    return "".join(chunks[index] for index in sorted(chunks))


def has_session_cookie(value: Any) -> bool:
    """True when the header already carries the session token (plain or chunked).

    Presence only, and only for the ``__Secure-`` prefixed cookie: the
    ``session_refresh_parse`` Rust unit is the fast path and parity with it is
    pinned by ``tests/governance/test_wave9_rust_parity.py``.
    """
    if value is None:
        return False
    raw = value if isinstance(value, str) else cookie_header_text(value)
    if not raw:
        return False
    prefix = SESSION_COOKIE_PREFIXES[0]
    for item in raw.split(";"):
        name, sep, _rest = item.partition("=")
        if not sep:
            continue
        name = name.strip()
        if name == prefix or name.startswith(prefix + "."):
            return True
    return False


__all__ = [
    "SESSION_COOKIE_PREFIXES",
    "cookie_header_text",
    "cookie_pairs",
    "cookie_value",
    "has_session_cookie",
    "session_token_from_cookie",
    "with_cookie",
]
