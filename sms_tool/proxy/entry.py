"""Unified, single-authority proxy entry parser and pool loader.

Current project already parses the bare ``host:port:user:pass`` form in two
places (``phone_proxy.normalize_proxy_url`` and ``proxy_pool.UpstreamProxy.
from_url``) with inconsistent behaviour.  This module provides one canonical,
full-format parser that covers:

- ``scheme://user:pass@host:port`` and ``scheme://host:port``
- ``user:pass@host:port`` (scheme defaults to ``default_scheme``)
- bare ``host:port:user:pass`` (provider UI form)
- bare ``host:port`` (no auth)
- IPv6 literals: ``[::1]:port``, ``[::1]:port:user:pass``, ``scheme://[::1]:port``
- socks5 / socks5h scheme aliasing (``socks`` -> ``socks5``)
- a config/env-driven pool loader and a random-or-index chooser (aligned with
  the external paypal-agreement-protocol ``proxy.py`` contract).

It is dependency-free beyond the standard library and reuses the existing
``phone_proxy.redact_proxy_url`` for masked display where available.
"""

from __future__ import annotations

import os
import random
import re
import secrets
import string
from dataclasses import dataclass
from typing import Any, Iterable, Mapping
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from ..kernel.native_loader import load_native_module

# Scheme aliases -> canonical scheme.
_SCHEME_ALIASES = {
    "socks": "socks5",
    "socks4": "socks4",
    "socks4a": "socks4a",
    "socks5": "socks5",
    "socks5h": "socks5h",
    "http": "http",
    "https": "https",
}
# socks-family proxies default to port 1080 when the port is missing; http(s)
# proxies cannot be guessed and stay as ``None`` (caller decides).
_SOCKS_DEFAULT_PORT = 1080
_HTTP_SCHEMES = {"http", "https"}
_SOCKS_SCHEMES = {"socks4", "socks4a", "socks5", "socks5h"}


def _mask_credentials(value: str) -> str:
    """Log-safe raw value with any inline credentials replaced by ``***``.

    Single authority across proxy parsing, screening, admin and probe logs.
    Covers every accepted proxy paste format:
    - ``scheme://user:pass@host[:port]`` (greedy to the last ``@`` in authority
      so passwords containing ``@`` never leak their suffix)
    - ``scheme://host:port:user:pass`` (including bracketed IPv6 hosts)
    - schemeless ``user:pass@host:port`` (only when ``:port`` follows, so email
      addresses stay untouched)
    - bare ``host:port:user:pass`` (including bracketed IPv6 hosts)
    - bare ``user:pass:host:port``
    """
    if _NATIVE_MASK_CREDENTIALS is not None and isinstance(value, str):
        return _NATIVE_MASK_CREDENTIALS(value)
    text = str(value or "")
    # 1) scheme://user:pass@host -> scheme://***:***@host (greedy to last @ in authority)
    text = re.sub(
        r"(?i)([a-z][a-z0-9+.-]*://)[^/\s]+@",
        r"\1***:***@",
        text,
    )
    # 2) scheme://host:port:user:pass -> scheme://host:port:***:***
    text = re.sub(
        r"(?i)([a-z][a-z0-9+.-]*://(?:\[[^\]]+\]|[^\s:@/]+):\d{1,5}):[^\s@/\'\"]+:[^\s/\'\"]+",
        r"\1:***:***",
        text,
    )
    # 3) schemeless user:pass@host:port -> ***:***@host:port (excludes emails without :port)
    text = re.sub(
        r"(?<![\w:/@.*-])[^\s:@/\\]+:[^\s@/\\]+@(?=(?:\[[^\]]+\]|[^\s@/\\]+):\d{1,5})",
        "***:***@",
        text,
    )
    # 4) bare host:port:user:pass -> host:port:***:***
    text = re.sub(
        r"(?i)(?<![\w.:/-])((?:\[[^\]]+\]|[^\s:@/]+):\d{1,5}):[^\s:@/\'\"]+:[^\s/\'\"]+",
        r"\1:***:***",
        text,
    )
    # 5) bare user:pass:host:port -> ***:***:host:port
    text = re.sub(
        r"(?i)(?<![\w.:/-])([^\s:@/\\]+):([^\s:@/\\]+):((?:\[[^\]]+\]|[^\s:@/\\]+):\d{1,5})",
        r"***:***:\3",
        text,
    )
    return text


@dataclass(frozen=True)
class ProxyEntry:
    """A parsed, normalized proxy endpoint."""

    host: str
    port: int
    username: str
    password: str
    scheme: str = "http"  # canonical scheme
    raw: str = ""  # original input (masked in ``masked``)

    @classmethod
    def parse(cls, raw: Any, default_scheme: str = "http") -> "ProxyEntry | None":
        """Parse any supported proxy form into a :class:`ProxyEntry`.

        Returns ``None`` when the input is empty or structurally invalid (e.g.
        an http/https proxy without a port, or an unknown scheme).
        """
        entry = parse_proxy(raw, default_scheme=default_scheme)
        return entry

    @property
    def url(self) -> str:
        """Standard ``scheme://user:pass@host:port`` form."""
        return proxy_to_url(self)

    @property
    def masked(self) -> str:
        """Log-safe representation without credentials."""
        return _mask_credentials(self.raw or self.url)

    @property
    def is_socks(self) -> bool:
        return self.scheme in _SOCKS_SCHEMES

    def to_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "scheme": self.scheme,
            "label": self.masked,
        }

    def __repr__(self) -> str:  # avoid leaking credentials in repr/logs
        return f"ProxyEntry(scheme={self.scheme}, host={self.host}, port={self.port})"


def _normalize_scheme(scheme: str) -> str | None:
    key = str(scheme or "").strip().lower()
    return _SCHEME_ALIASES.get(key)


def _normalize_host(host: str) -> str | None:
    host = str(host or "").strip()
    if not host:
        return None
    # strip IPv6 brackets for the bare form, keep the canonical host w/o brackets
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host


def parse_proxy(raw: Any, default_scheme: str = "http") -> ProxyEntry | None:
    """Parse ``raw`` into a :class:`ProxyEntry`.

    Supported forms (see module docstring).  ``default_scheme`` applies only
    when the input has no scheme; it is itself normalized (``socks`` -> socks5).
    """
    if _NATIVE_PARSE_PROXY is not None and (raw is None or isinstance(raw, str)) and isinstance(default_scheme, str):
        parsed_tuple = _NATIVE_PARSE_PROXY(raw, default_scheme)
        return ProxyEntry(*parsed_tuple) if parsed_tuple is not None else None
    value = str(raw or "").strip()
    if not value:
        return None
    # The desktop field is commonly filled with Chinese punctuation; accept
    # a full-width colon for the provider's four-part form as well.
    value = value.replace("：", ":")

    default = _normalize_scheme(default_scheme) or "http"
    scheme: str = default
    rest = value
    if "://" in value:
        scheme_raw, rest = value.split("://", 1)
        normalized = _normalize_scheme(scheme_raw)
        if normalized is None:
            return None
        scheme = normalized

    # At this point ``rest`` is everything after any ``scheme://`` prefix.
    # It may still carry an explicit ``user:pass@host[:port]`` (from a value
    # like ``user:pass@host:port`` where scheme was implied) or the bare
    # ``host:port:user:pass`` provider form.

    # 1) explicit userinfo: user:pass@host[:port] or user@host[:port]
    if "@" in rest:
        userinfo, hostport = rest.rsplit("@", 1)
        if ":" in userinfo:
            username, password = userinfo.split(":", 1)
        else:
            username, password = userinfo, ""
        host, port = _split_host_port(hostport, scheme)
        host = _normalize_host(host)
        if not host:
            return None
        resolved_port = _resolve_port(port, scheme)
        if resolved_port is None:
            return None
        return ProxyEntry(
            host=host,
            port=resolved_port,
            username=unquote(username),
            password=unquote(password),
            scheme=scheme,
            raw=value,
        )

    # 2) bare host:port:user:pass (4 fields) — provider UI form
    parts = rest.split(":")
    if len(parts) == 4:
        host_candidate, port_candidate, user_candidate, pass_candidate = parts
        if _is_port(port_candidate):
            host = _normalize_host(host_candidate)
            if not host:
                return None
            return ProxyEntry(
                host=host,
                port=int(port_candidate),
                username=unquote(user_candidate),
                password=unquote(pass_candidate),
                scheme=scheme,
                raw=value,
            )
        # else fall through to host:port:password-with-colons?  Treat the
        # extra fields conservatively: not a valid 4-segment form.

    # 3) IPv6 bare: [::1]:port or [::1]:port:user:pass
    if rest.startswith("["):
        host, port = _split_host_port(rest, scheme)
        host = _normalize_host(host)
        if not host:
            return None
        if port is None and len(rest.split(":")) > 2:
            # "[::1]:port:user:pass" — userinfo embedded after the bracketed host
            inner = rest[1:].split("]:", 1)
            if len(inner) == 2:
                port_s, creds = inner[1].split(":", 1)
                if _is_port(port_s):
                    userinfo = creds.split(":", 1)
                    username = unquote(userinfo[0])
                    password = unquote(userinfo[1]) if len(userinfo) > 1 else ""
                    return ProxyEntry(
                        host=host,
                        port=int(port_s),
                        username=username,
                        password=password,
                        scheme=scheme,
                        raw=value,
                    )
        resolved_port = _resolve_port(port, scheme)
        if resolved_port is None:
            return None
        return ProxyEntry(
            host=host,
            port=resolved_port,
            username="",
            password="",
            scheme=scheme,
            raw=value,
        )

    # 4) plain host[:port]
    host, port = _split_host_port(rest, scheme)
    host = _normalize_host(host)
    if not host:
        return None
    resolved_port = _resolve_port(port, scheme)
    if resolved_port is None:
        # http/https without a port is ambiguous -> refuse (caller must give one)
        return None
    return ProxyEntry(
        host=host,
        port=resolved_port,
        username="",
        password="",
        scheme=scheme,
        raw=value,
    )


def _split_host_port(hostport: str, scheme: str) -> tuple[str, int | None]:
    """Split ``host[:port]``; IPv6-aware.  Returns (host, port|None)."""
    hostport = str(hostport or "").strip()
    if hostport.startswith("["):
        # bracketed IPv6: [::1] or [::1]:port
        end = hostport.find("]")
        if end == -1:
            return "", None
        host = hostport[1:end]
        tail = hostport[end + 1 :]
        if tail.startswith(":"):
            port_s = tail[1:]
            return host, int(port_s) if _is_port(port_s) else None
        return host, None
    # unbracketed: could be bare IPv6 without port — not supported as a proxy
    if hostport.count(":") > 1:
        # multiple colons with no brackets: ambiguous, refuse host
        return "", None
    if ":" in hostport:
        host, port_s = hostport.rsplit(":", 1)
        return host, int(port_s) if _is_port(port_s) else None
    return hostport, None


def _is_port(value: Any) -> bool:
    try:
        port = int(value)
    except (TypeError, ValueError):
        return False
    return 1 <= port <= 65535


def _resolve_port(port: int | None, scheme: str) -> int | None:
    """Final port for an entry, or ``None`` when it cannot be determined.

    An explicit port always wins.  A missing port is only defaulted for the
    socks family (1080); http/https proxy ports cannot be guessed, so a missing
    one makes the entry invalid regardless of which parse branch reached here.
    """
    if port is not None:
        return port
    if scheme in _SOCKS_SCHEMES:
        return _SOCKS_DEFAULT_PORT
    return None


def proxy_to_url(entry: ProxyEntry) -> str:
    """Render a :class:`ProxyEntry` as ``scheme://user:pass@host:port``."""
    host = entry.host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = host if not entry.port else f"{host}:{entry.port}"
    if entry.username:
        auth = quote(entry.username, safe="-._~")
        if entry.password:
            auth += ":" + quote(entry.password, safe="-._~")
        netloc = f"{auth}@{netloc}"
    return urlunsplit((entry.scheme, netloc, "", "", ""))


# ──────────────────── Session / region rotation (single authority) ───────────
#
# Sticky-session id refresh and exit-region retargeting for dynamic upstream
# proxies used to live in both ``phone_proxy`` (registration/phone) and
# ``paypal_proxy`` (payment) with divergent regexes, TTL units, and duplicate
# ``_rebuild_proxy_url`` copies.  They now delegate to the functions below so the
# same provider proxy is rotated identically regardless of the calling flow.
#
# Supported provider templates:
#   * Cliproxy / Novproxy — username carries ``region-XX`` and ``-sid-<id>-t-<n>``.
#   * 9http / 9proxy      — username carries ``geo-XX`` and ``-sid-<id>-ttl-<n>``;
#     the region tag is ``geo`` rather than ``region``, so both spellings are
#     matched and — critically — the *original* tag is preserved when
#     retargeting, otherwise ``geo-VN`` would be rewritten to ``region-US`` and
#     the provider would reject the credential.
#   * Kookeey / ippeak    — password shaped ``BASE-CC-SESSION-TTL`` (TTL like
#     ``5m`` / ``30s`` / ``1h`` / ``1d``); the TTL unit set is the superset of
#     both historical implementations so seconds/days sessions rotate too.
#   * rola                — username shaped ``BASE_<sid>-country-XX``; the region
#     tag is spelled ``country``, so it must be in the tag set below or both
#     rotation and retargeting silently no-op on it.

_REGION_TAG = r"(?P<tag>region|geo|country)"
_USER_REGION_RE = re.compile(rf"(^|[-_]){_REGION_TAG}(?P<sep>[-_])[A-Za-z]{{2}}(?=[-_]|$)")
_USER_SID_RE = re.compile(
    r"(?:(?<=-sid-)|(?<=_sid_)|(?<=-sess-)|(?<=_sess_)|(?<=-sessid-)|(?<=_sessid_)|(?<=-session-)|(?<=_session_))[A-Za-z0-9]+(?=[_-]|$)",
    re.IGNORECASE,
)
USER_SID_RE = _USER_SID_RE
# rola puts its sticky session id between the final ``_`` and the region tag
# (``SYNTHACCT7tbr_1-country-vn``).  Probed 2026-09-12 against the live gateway:
# the provider accepts an *arbitrary* token there -- a random 4-char id
# (``aZ3q``) and an out-of-range ``_99`` both returned 200 with a fresh VN egress
# IP.  So this is a session id, not a pre-provisioned 1..N slot index, and
# rotating it is safe.  Do not "fix" this into a bounded 1..N counter.
_ROLA_SID_RE = re.compile(rf"(?<=_)[A-Za-z0-9]+(?=-{_REGION_TAG}-[A-Za-z]{{2}}(?=[_:]|$))")
_KOOKEEY_PW_RE = re.compile(r"^(?P<base>.+?)-(?P<cc>[A-Za-z]{2})-(?P<sid>[A-Za-z0-9]+)-(?P<ttl>\d+[smhd])$")
_PW_REGION_RE = re.compile(
    r"(?P<prefix>(?:^|[-_])(?:country|region|geo)[-_])(?P<cc>[A-Za-z]{2})(?=[-_]|$)", re.IGNORECASE
)
_PW_SID_RE = re.compile(
    r"(?:(?<=-sid-)|(?<=_sid_)|(?<=-sess-)|(?<=_sess_)|(?<=-sessid-)|(?<=_sessid_)|(?<=-session-)|(?<=_session_)|(?<=_session-))[A-Za-z0-9]+(?=[_-]|$)",
    re.IGNORECASE,
)
# NOTE: the tag group must stay *non-capturing* here — ``infer_region`` reads
# ``match.group(1)`` as the country code, so a capturing tag group would make it
# return ``"GEO"`` instead of ``"VN"``.
# ``cc`` is Oxylabs' country tag (``customer-USER-cc-JP-sessid-N``); without it the
# username tail falls through to the last-2-chars fallback and returns "CC".
_INFER_USER_REGION_RE = re.compile(r"(?:region|geo|country|cc)-([A-Za-z]{2})(?=$|[-_:])")
_INFER_KOOKEEY_PW_RE = re.compile(r"^.+?-([A-Za-z]{2})-[A-Za-z0-9]+-\d+[smhd]$")
_INFER_USER_TAIL_RE = re.compile(r"-([A-Za-z]{2})(?:-[A-Za-z0-9]+)?$")
_IPWO_CUSTOM_ZONE_RE = re.compile(
    r"(?P<prefix>(?:^|[_-])custom[_-]zone[_-])(?P<cc>[A-Za-z]{2})(?=$|[_-])",
    re.IGNORECASE,
)


# ── Proxy string helpers (moved here from ``phone_proxy`` on 2026-11-20) ─────
#
# ADR-0011 established that these three were *defined* in ``phone_proxy`` while
# the parse/rewrite authority lives here, and that collapsing the wrapper chain
# would require moving the definitions first. That precondition is now met: the
# definitions live here, ``phone_proxy`` keeps same-signature delegating shells
# (including ``empty_placeholder``'s two lane-specific defaults), and the payment
# lane imports this module directly instead of borrowing the phone lane's name.
# Rule 13 therefore covers six helpers, not five.

_NATIVE_PROXY_ENTRY = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.normalize_proxy_url", "RUST_ANYTHING_UNIT_NORMALIZE_PROXY_URL"
)
_NATIVE_MASK_CREDENTIALS = getattr(_NATIVE_PROXY_ENTRY, "_mask_credentials", None)
_NATIVE_REDACT_PROXY_TEXT = getattr(_NATIVE_PROXY_ENTRY, "redact_proxy_text", None)
_NATIVE_RETARGET_REGION = getattr(_NATIVE_PROXY_ENTRY, "retarget_region", None)
_NATIVE_INFER_REGION = getattr(_NATIVE_PROXY_ENTRY, "infer_region", None)
_NATIVE_PARSE_PROXY = getattr(_NATIVE_PROXY_ENTRY, "parse_proxy", None)
_NATIVE_PARSE_PROXY_LIST = getattr(_NATIVE_PROXY_ENTRY, "parse_proxy_list", None)
_NATIVE_ROTATE_SESSION = getattr(_NATIVE_PROXY_ENTRY, "rotate_session", None)
_NATIVE_NORMALIZE_PROXY_URL_BATCH = getattr(_NATIVE_PROXY_ENTRY, "normalize_proxy_url_batch", None)
_NATIVE_PROXY_ENDPOINTS_BATCH = getattr(_NATIVE_PROXY_ENTRY, "proxy_endpoints_batch", None)


def normalize_proxy_url(proxy: str | None, default_scheme: str = "http") -> str:
    if (
        _NATIVE_PROXY_ENTRY is not None
        and (proxy is None or isinstance(proxy, str))
        and isinstance(default_scheme, str)
    ):
        return _NATIVE_PROXY_ENTRY.normalize_proxy_url(proxy, default_scheme)
    # ``None`` is accepted because every caller passes an optional configured
    # value and the body already normalises it through ``str(proxy or "")``.
    value = str(proxy or "").strip()
    if not value:
        return ""
    # The unified single-authority parser first; fall back to the historical
    # permissive logic (e.g. http proxy without a port) when the strict parser
    # refuses (returns None) so behaviour stays backward-compatible.
    entry = parse_proxy(value, default_scheme=default_scheme)
    if entry is not None:
        return proxy_to_url(entry)
    scheme = ""
    rest = value
    if "://" in value:
        scheme, rest = value.split("://", 1)
    parts = rest.split(":")
    # Provider UI often emits host:port:user:pass.  Convert it to the standard
    # URL form expected by requests/curl_cffi/Playwright.
    if "@" not in rest and len(parts) == 4 and "." in parts[0] and parts[1].isdigit():
        host, port, user, password = parts
        return f"{scheme or default_scheme}://{quote(user, safe='-._~')}:{quote(password, safe='-._~')}@{host}:{port}"
    if not scheme:
        return f"{default_scheme}://{rest}"
    return value


def redact_proxy_url(proxy: str | None, empty_placeholder: str = "DIRECT") -> str:
    """Return a log-safe proxy URL with credentials replaced by ``***:***``.

    ``empty_placeholder`` lets callers signal a missing proxy (``"DIRECT"`` for
    paypal-proxy paths, ``""`` for phone-registration paths).
    """
    if (
        _NATIVE_PROXY_ENTRY is not None
        and (proxy is None or isinstance(proxy, str))
        and isinstance(empty_placeholder, str)
    ):
        return _NATIVE_PROXY_ENTRY.redact_proxy_url(proxy, empty_placeholder)
    value = normalize_proxy_url(proxy or "")
    if not value:
        return empty_placeholder
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        if not host:
            return "***"
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parsed.port:
            host = f"{host}:{parsed.port}"
        auth = "***:***@" if parsed.username is not None else ""
        return urlunsplit((parsed.scheme or "http", f"{auth}{host}", parsed.path, parsed.query, parsed.fragment))
    except Exception:
        return "***"


def redact_proxy_text(value: Any, proxy: str | None = None) -> str:
    """Redact proxy-credential substrings from an arbitrary text."""
    if (
        _NATIVE_REDACT_PROXY_TEXT is not None
        and (value is None or isinstance(value, str))
        and (proxy is None or isinstance(proxy, str))
    ):
        return _NATIVE_REDACT_PROXY_TEXT(value, proxy)
    text = str(value or "")
    raw = str(proxy or "").strip()
    normalized = normalize_proxy_url(proxy or "")
    if normalized:
        redacted_canonical = redact_proxy_url(normalized, empty_placeholder="")
        if raw:
            text = text.replace(raw, redacted_canonical)
        # Replace both the exact normalized form and common suffix variants
        # (trailing slash / ?query) that log paths usually carry.
        text = text.replace(normalized, redacted_canonical)
        if normalized.endswith("/"):
            text = text.replace(normalized[:-1], redacted_canonical)
    # Embedded ``protocol://user:pass@host`` patterns — keep scheme so the
    # result is still recognisable as a proxy URL. The character class is greedy
    # up to the **last** ``@`` inside the authority (``[^/\s]*`` cannot cross a
    # path or whitespace), matching ``urlsplit`` — which splits at the last
    # ``@`` — and ``proxy.entry._mask_credentials``. Keying on the first ``@``
    # (``[^/@\s]+``) left the tail of a password containing ``@`` visible:
    # ``http://alice:p@ss@host:1`` rendered as ``http://***:***@ss@host:1``.
    text = re.sub(
        r"(?i)\b((?:https?|socks5h?)://)[^/\s]*@",
        r"\1***:***@",
        text,
    )
    # ``host:port:user:pass`` form (4 colon-separated fields) — keep ``host:port``.
    text = re.sub(
        r"(?i)\b([a-z0-9.\-]+:\d+):[^\s'\"]+:[^\s'\"]+",
        r"\1:***:***",
        text,
    )
    return text


MIN_STICKY_SID_LENGTH = 8


def _random_session_id(length: int, *, digits_only: bool = False, avoid: str = "") -> str:
    """Random replacement id preserving the original length (min 1).

    ``avoid`` is the previous value, and the result is guaranteed to differ from
    it.  A collision is not hypothetical: rola's ids are ``_1``..``_10``, so a
    one-character id lands back on itself 1 time in 10 (measured -- one of ten
    rotations was a silent no-op) and the two-character ``_10`` 1 time in 100.
    Either case keeps the same sticky session on a retry whose entire purpose is
    to change it.

    The collision is resolved deterministically by stepping the last symbol
    forward in the alphabet rather than re-rolling, so a caller can rely on
    "rotated" actually meaning rotated.

    ``secrets`` (not ``random``) because the id selects a sticky egress session:
    a predictable value lets someone else force a shared IP, which is the same
    class of failure the ``avoid`` rule above exists to prevent.
    """
    alphabet = string.digits if digits_only else (string.ascii_letters + string.digits)
    size = max(1, int(length or 8))
    value = "".join(secrets.choice(alphabet) for _ in range(size))
    if value != avoid:
        return value
    last = value[-1]
    return value[:-1] + alphabet[(alphabet.index(last) + 1) % len(alphabet)]


_ORIG_RANDOM_SESSION_ID = _random_session_id


def rebuild_proxy_credentials(parsed: Any, username: str, password: str) -> str:
    """Rebuild a proxy URL from a ``urlsplit`` result with new user/pass.

    Preserves scheme, host (IPv6-safe), port, path, query, and fragment.  Auth is
    omitted entirely when ``username`` is empty rather than emitting ``:@host``.
    """
    host = parsed.hostname or ""
    if not host:
        return parsed.geturl()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port:
        host = f"{host}:{parsed.port}"
    if username:
        auth = quote(username, safe="-._~")
        if password:
            auth += ":" + quote(password, safe="-._~")
        host = f"{auth}@{host}"
    return urlunsplit((parsed.scheme or "http", host, parsed.path, parsed.query, parsed.fragment))


def retarget_region(proxy: str, iso_code: str) -> str:
    """Change only the exit region/country, preserving the sticky session id.

    Handles Cliproxy/9http/Rola/ProxyLane ``region/geo/country-XX``, IPWO
    ``custom_zone_XX`` usernames, and Kookeey/IPRoyal password templates.
    Returns the input unchanged when no known template matches.
    """
    if _NATIVE_RETARGET_REGION is not None and isinstance(proxy, str) and isinstance(iso_code, str):
        return _NATIVE_RETARGET_REGION(proxy, iso_code)
    value = str(proxy or "")
    iso = str(iso_code or "").strip().upper()
    if not value or not iso:
        return value
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if not username and not password:
        return value
    changed = False
    new_user, count = _USER_REGION_RE.subn(
        lambda m: f"{m.group(1)}{m.group('tag')}{m.group('sep')}{iso}", username, count=1
    )
    if count:
        username = new_user
        changed = True
    new_user, count = _IPWO_CUSTOM_ZONE_RE.subn(lambda match: f"{match.group('prefix')}{iso}", username, count=1)
    if count:
        username = new_user
        changed = True
    match = _KOOKEEY_PW_RE.match(password)
    if match:
        password = f"{match.group('base')}-{iso}-{match.group('sid')}-{match.group('ttl')}"
        changed = True
    else:
        new_pw, count = _PW_REGION_RE.subn(
            lambda m: f"{m.group('prefix')}{iso.lower() if m.group('cc').islower() else iso}",
            password,
            count=1,
        )
        if count:
            password = new_pw
            changed = True
    return rebuild_proxy_credentials(parsed, username, password) if changed else value


def rotate_session(proxy: str, iso_code: str = "") -> str:
    """Refresh the sticky session id, optionally retargeting the exit region.

    With an empty ``iso_code`` only the session id changes (region preserved);
    with a country the region is retargeted in the same pass. Covers 9http,
    Cliproxy, Novproxy, Rola, Kookeey, IPWO, IPRoyal, ProxyLane, and Decodo.
    """
    if (
        _NATIVE_ROTATE_SESSION is not None
        and _random_session_id is _ORIG_RANDOM_SESSION_ID
        and isinstance(proxy, str)
        and isinstance(iso_code, str)
    ):
        return _NATIVE_ROTATE_SESSION(proxy, iso_code, os.urandom(32))
    value = str(proxy or "")
    if not value:
        return value
    iso = str(iso_code or "").strip().upper()
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if not username and not password:
        return value
    changed = False
    if iso:
        new_user, count = _USER_REGION_RE.subn(
            lambda m: f"{m.group(1)}{m.group('tag')}{m.group('sep')}{iso}", username, count=1
        )
        if count:
            username = new_user
            changed = True
        new_user, count = _IPWO_CUSTOM_ZONE_RE.subn(lambda match: f"{match.group('prefix')}{iso}", username, count=1)
        if count:
            username = new_user
            changed = True
    new_user, count = _USER_SID_RE.subn(
        lambda m: _random_session_id(
            max(MIN_STICKY_SID_LENGTH, len(m.group(0))),
            digits_only=m.group(0).isdigit(),
            avoid=m.group(0),
        ),
        username,
        count=1,
    )
    if count:
        username = new_user
        changed = True
    new_user, count = _ROLA_SID_RE.subn(
        lambda m: _random_session_id(
            max(MIN_STICKY_SID_LENGTH, len(m.group(0))),
            digits_only=m.group(0).isdigit(),
            avoid=m.group(0),
        ),
        username,
        count=1,
    )
    if count:
        username = new_user
        changed = True
    match = _KOOKEEY_PW_RE.match(password)
    if match:
        country = iso or match.group("cc").upper()
        sid = _random_session_id(
            max(MIN_STICKY_SID_LENGTH, len(match.group("sid"))),
            digits_only=match.group("sid").isdigit(),
            avoid=match.group("sid"),
        )
        password = f"{match.group('base')}-{country}-{sid}-{match.group('ttl')}"
        changed = True
    else:
        if iso:
            new_pw, count = _PW_REGION_RE.subn(
                lambda m: f"{m.group('prefix')}{iso.lower() if m.group('cc').islower() else iso}",
                password,
                count=1,
            )
            if count:
                password = new_pw
                changed = True
        new_pw, count = _PW_SID_RE.subn(
            lambda m: _random_session_id(
                max(MIN_STICKY_SID_LENGTH, len(m.group(0))),
                digits_only=m.group(0).isdigit(),
                avoid=m.group(0),
            ),
            password,
            count=1,
        )
        if count:
            password = new_pw
            changed = True
    return rebuild_proxy_credentials(parsed, username, password) if changed else value


def strip_session_id(proxy: str) -> str:
    """Replace any dynamic sticky-session token with ``SESSION`` for stable keying.

    Single authority shared by ``ProxyHealthTracker`` and payment proxy state so
    per-attempt rotated sessions collapse onto their template key instead of
    growing health files unboundedly.
    """
    if _NATIVE_PROXY_ENTRY is not None and isinstance(proxy, str):
        return _NATIVE_PROXY_ENTRY.strip_session_id(proxy)
    value = normalize_proxy_url(proxy)
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if not username and not password:
        return value
    username = _USER_SID_RE.sub("SESSION", username, count=1)
    username = _ROLA_SID_RE.sub("SESSION", username, count=1)
    if _KOOKEEY_PW_RE.match(password):
        password = _KOOKEEY_PW_RE.sub(r"\g<base>-\g<cc>-SESSION-\g<ttl>", password, count=1)
    else:
        password = _PW_SID_RE.sub("SESSION", password, count=1)
    return rebuild_proxy_credentials(parsed, username, password)


def infer_region(proxy: str) -> str:
    """Best-effort exit-country inference from a proxy's credential template."""
    if _NATIVE_INFER_REGION is not None and isinstance(proxy, str):
        return _NATIVE_INFER_REGION(proxy)
    value = str(proxy or "")
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
    except Exception:
        return ""
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    match = _INFER_USER_REGION_RE.search(username)
    if match:
        return match.group(1).upper()
    match = _IPWO_CUSTOM_ZONE_RE.search(username)
    if match:
        return match.group("cc").upper()
    match = _INFER_KOOKEEY_PW_RE.match(password)
    if match:
        return match.group(1).upper()
    match = _INFER_USER_TAIL_RE.search(username)
    return match.group(1).upper() if match else ""


def infer_proxy_country(proxy: str) -> str:
    """Exit-country inference over any supported proxy form.

    ``infer_region`` only reads the credential template, so it needs the
    ``scheme://user:pass@host:port`` shape.  Provider UIs paste the bare
    ``host:port:user:pass`` form instead, and reading that with ``urlsplit``
    finds no username at all -- the guess silently becomes ``""``.  Parse first
    (the strict parser covers every documented form) and fall back to the raw
    string so the permissive shapes ``phone_proxy.normalize_proxy_url`` accepts
    still resolve.

    This is the definition site: ``paypal_proxy.infer_proxy_country`` is a thin
    wrapper over it (Boundary Rule 13), so the registration lane can learn its
    exit country without importing a PayPal-named module.
    """
    if _NATIVE_PROXY_ENTRY is not None and isinstance(proxy, str):
        return _NATIVE_PROXY_ENTRY.infer_proxy_country(proxy)
    value = str(proxy or "").strip()
    if not value:
        return ""
    entry = parse_proxy(value)
    return infer_region(entry.url if entry is not None else value)


def resolve_registration_country(
    proxy: str | None,
    *,
    measured_country: str = "",
    affinity_country: str = "",
) -> str:
    """Registration country column: measured exit geo first, credential tag last.

    Sticky-session gateways like Proxy302 encode only ``-session-xxx`` with no
    ``country-XX`` tag, so ``infer_proxy_country`` alone yields ``""`` and the
    desktop 注册区 column stays blank despite measured exit geo being present.
    """
    for candidate in (measured_country, affinity_country):
        code = str(candidate or "").strip().upper()
        if len(code) == 2 and code.isalpha():
            return code
    return infer_proxy_country(proxy or "") or ""


def load_proxy_pool(
    config: Mapping[str, Any] | None = None,
    *,
    env_prefix: str = "PROXY",
    keys: Iterable[str] = ("proxy_pool", "proxies"),
) -> list[ProxyEntry]:
    """Load a proxy pool from (in priority order) environment variables then
    ``config``.

    Environment: ``<PREFIX>_POOL`` (comma / newline separated) and
    ``<PREFIX>_URL`` (single URL).  Config: entries under ``keys`` from a dict
    (``paypal`` section is the usual container).  Invalid entries are skipped.
    """
    prefix = str(env_prefix or "PROXY").strip().upper()
    raw_items: list[str] = []

    for var in (f"{prefix}_POOL", f"{prefix}_POOL_URL"):
        value = (os.environ.get(var) or "").strip()
        if value:
            raw_items.extend(_split_pool_text(value))

    env_single = (os.environ.get(f"{prefix}_URL") or "").strip()
    if env_single:
        raw_items.append(env_single)

    if isinstance(config, Mapping):
        cfg = dict(config)
        # also allow nested containers like {"paypal": {"proxy_pool": [...]}}
        nested = {}
        for nested_key in ("paypal", "protocol_payments", "proxy"):
            if isinstance(cfg.get(nested_key), Mapping):
                nested.update(dict(cfg[nested_key]))
        search = {**nested, **cfg}
        for key in keys:
            value = search.get(key)
            if isinstance(value, str):
                raw_items.extend(_split_pool_text(value))
            elif isinstance(value, (list, tuple)):
                for item in value:
                    if isinstance(item, str):
                        raw_items.extend(_split_pool_text(item))

    return parse_proxy_list(raw_items)


def _split_pool_text(text: str) -> list[str]:
    """Split a pool string on commas and/or newlines, stripping empties."""
    result: list[str] = []
    for part in str(text or "").replace("\n", ",").split(","):
        part = part.strip()
        if part:
            result.append(part)
    return result


def choose_proxy_entry(
    pool: Iterable[ProxyEntry] | None,
    index: int | None = None,
) -> ProxyEntry | None:
    """Pick a proxy entry from ``pool`` — random, or by ``index`` (clamped)."""
    entries = list(pool or [])
    if not entries:
        return None
    if index is not None:
        idx = int(index) % len(entries)
        return entries[idx]
    return random.choice(entries)


def resolve_proxy_value(
    raw: Any,
    default_scheme: str = "http",
) -> str:
    """Resolve a single ``--proxy`` CLI value to one canonical proxy URL.

    The frontend batch/extract modules pass a single ``--proxy`` string that may
    hold any of:

    - one URL-form proxy (``scheme://user:pass@host:port``)
    - one bare credential proxy (``host:port:user:pass``)
    - a proxy pool (comma / newline separated) — the first usable candidate is
      picked and normalized into a canonical endpoint.

    Returns ``""`` when nothing usable is found.  The returned value is always
    canonical URL form, so callers (``payment_stage_args`` / batch routing) can
    rely on a single-URL string downstream.
    """
    value = str(raw or "").strip()
    if not value:
        return ""

    # A pool string usually contains a comma or a newline.  Split, then pick the
    # first entry that parses into a canonical endpoint.  A single value with no
    # separators also passes through here so every form is normalized uniformly.
    parts = _split_pool_text(value)
    for part in parts:
        entry = parse_proxy(part, default_scheme=default_scheme)
        if entry is not None:
            return entry.url
    return ""


def normalize_proxy_url_batch(raw: Iterable[Any], default_scheme: str = "http") -> list[str]:
    """Normalize and deduplicate an iterable of proxy strings in one pass."""
    items = [str(item or "").strip() for item in (raw or ())]
    if _NATIVE_NORMALIZE_PROXY_URL_BATCH is not None and isinstance(default_scheme, str):
        return _NATIVE_NORMALIZE_PROXY_URL_BATCH(items, default_scheme)
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        proxy = normalize_proxy_url(item, default_scheme=default_scheme)
        if proxy and proxy not in seen:
            seen.add(proxy)
            result.append(proxy)
    return result


def proxy_endpoints_batch(raw: Iterable[Any]) -> tuple[list[str], list[str]]:
    """Return ``(sorted_endpoints, sorted_credentials)`` for a proxy pool in one pass."""
    items = [str(item or "").strip() for item in (raw or ())]
    if _NATIVE_PROXY_ENDPOINTS_BATCH is not None:
        return _NATIVE_PROXY_ENDPOINTS_BATCH(items)
    endpoints: set[str] = set()
    creds: set[str] = set()
    for item in items:
        if not item:
            continue
        entry = parse_proxy(item)
        if entry and entry.host and entry.port:
            endpoints.add(f"{entry.host.lower()}:{entry.port}")
            creds.add(proxy_to_url(entry))
        else:
            endpoints.add(item)
    return sorted(endpoints), sorted(creds)


def parse_proxy_list(raw: Iterable[Any], default_scheme: str = "http") -> list[ProxyEntry]:
    """Parse an iterable of proxy strings into entries (dedup by full credential)."""
    if _NATIVE_PARSE_PROXY_LIST is not None and isinstance(default_scheme, str):
        items = list(raw or [])
        if all(item is None or isinstance(item, str) for item in items):
            return [
                ProxyEntry(*row) for row in _NATIVE_PARSE_PROXY_LIST([item or "" for item in items], default_scheme)
            ]
    entries: list[ProxyEntry] = []
    # The password is part of the key: providers like Kookeey/IPRoyal carry the
    # sticky session id in it (``pass-US-sid123-5m``), so keying on
    # (scheme, host, port, username) collapsed an N-session pool into one exit
    # (2026-12-28 scan X1). Mirrors ``normalize_proxy_url_batch``'s full-URL dedup.
    seen: set[tuple[str, str, int, str, str]] = set()
    for item in raw or []:
        entry = parse_proxy(item, default_scheme=default_scheme)
        if entry is None:
            continue
        key = (entry.scheme, entry.host, entry.port, entry.username, entry.password)
        if key in seen:
            continue
        seen.add(key)
        entries.append(entry)
    return entries


def build_proxy_config(
    enabled: bool | None = None,
    index: int | None = None,
    config: Mapping[str, Any] | None = None,
    *,
    env_prefix: str = "PROXY",
) -> dict[str, Any]:
    """Build a proxy config dict aligned with the external proxy.py contract.

    Returns ``{"enabled": bool, "entry": ProxyEntry|None, "proxy_url": str}``.
    ``enabled`` defaults to the ``<PREFIX>_ENABLED`` env var (or False).
    """
    prefix = str(env_prefix or "PROXY").strip().upper()
    if enabled is None:
        env_enabled = (os.environ.get(f"{prefix}_ENABLED") or "").strip().lower()
        enabled = env_enabled in {"1", "true", "yes", "on"}
    pool = load_proxy_pool(config, env_prefix=env_prefix)
    entry = choose_proxy_entry(pool, index=index) if enabled and pool else None
    return {
        "enabled": bool(enabled),
        "entry": entry,
        "proxy_url": entry.url if entry else "",
    }
