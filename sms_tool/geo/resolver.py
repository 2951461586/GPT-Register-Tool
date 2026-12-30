"""Exit-geo resolution: one cache, one endpoint list, one precedence chain.

Precedence
----------
1. **hint** — a country already known from the credential template
   (``proxy_entry.infer_region``) or supplied by the caller. Zero cost, no
   network. Used as-is when no verification is requested.
2. **probe** — measure the real egress. Only runs when the hint is missing, or
   when ``verify_hint`` is on and the caller wants the hint confirmed.
3. **empty** — any failure degrades to an empty :class:`ProxyGeo`; callers fall
   back to their configured locale. Nothing here ever raises.

Why the hint wins by default
----------------------------
The protocol registration path previously called ``infer_region`` synchronously
on every account. Making it always probe would put a network round-trip on the
registration hot path for proxies that already advertise their region. The hint
is authoritative until a probe says otherwise, which keeps the common case free.

Endpoint order
--------------
``cloudflare.com/cdn-cgi/trace`` first: it is plain text (no JSON parse, no
third-party rate limit) and — more importantly — OpenAI sits behind Cloudflare,
so a success there is also a reachability signal for the real target. It only
yields ``ip`` + ``country``, so callers that need ``timezone`` / ``org`` keep
walking the JSON endpoints.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

from ..proxy.entry import load_native_module, normalize_proxy_url, strip_session_id

_NATIVE_GEO_PAYLOAD_PARSE = load_native_module(
    "sms-kernel-rs",
    "sms_kernel_rs.geo_payload_parse",
    "RUST_ANYTHING_UNIT_GEO_PAYLOAD_PARSE",
)
_NATIVE_EXTRACT_ASN = getattr(_NATIVE_GEO_PAYLOAD_PARSE, "_extract_asn", None)
_NATIVE_PARSE_TRACE_FIELDS = getattr(_NATIVE_GEO_PAYLOAD_PARSE, "_parse_trace_fields", None)
_NATIVE_NORMALIZE_GEO_FIELDS = getattr(_NATIVE_GEO_PAYLOAD_PARSE, "_normalize_geo_fields", None)

logger = logging.getLogger(__name__)

# Chrome desktop UA used only for the geo probe request headers (aligned with AUTH_FINGERPRINT_PROFILES["chrome150"]).
CHROME_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)

DEFAULT_TIMEOUT = 6.0
# Successful lookups are cached for 30 min. Proxy exit IPs are sticky but do
# rotate (see ``proxy_entry.rotate_session``), so this must not be forever.
POSITIVE_TTL = 1800.0
# A failed probe is cached briefly only so a dead proxy does not get re-probed
# on every account in a batch. The old code cached failures permanently, which
# meant one network hiccup disabled geo detection for the rest of the process.
NEGATIVE_TTL = 60.0
# Bounded cache size. A rotation-heavy run measures a new exit per account and
# used to keep every one of them for the life of the process; 512 is far above
# the working set of a live pool while still capping a long batch.
MAX_CACHE_ENTRIES = 512

_TRACE_ENDPOINT = "https://cloudflare.com/cdn-cgi/trace"

# (url, kind) — ``trace`` is plain text, ``json`` returns a geo document.
GEO_ENDPOINTS: tuple[tuple[str, str], ...] = (
    (_TRACE_ENDPOINT, "trace"),
    ("https://ipwho.is/", "json"),
    ("https://ipapi.co/json/", "json"),
    ("https://ipinfo.io/json", "json"),
)

_LOC_RE = re.compile(r"^loc=([A-Za-z]{2})\s*$", re.MULTILINE)
_TRACE_IP_RE = re.compile(r"^ip=([^\s]+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class ProxyGeo:
    """One proxy's measured (or inferred) exit geography.

    ``source`` is how the answer was obtained and is carried through so callers
    can decide how much to trust it: ``hint`` is free but unverified, ``probe``
    is measured, ``cache`` is a previous measurement, ``none`` means unknown.
    """

    ip: str = ""
    country: str = ""
    region: str = ""
    city: str = ""
    timezone: str = ""
    org: str = ""
    source: str = "none"
    # ── IP intelligence (2026-10-26) ────────────────────────────────────────
    # Added for the proxy-screening layer (sms_tool/proxy/screening.py). They
    # live on ProxyGeo rather than in a parallel struct because the geo probe
    # already fetches the documents that carry them: throwing the ASN/ISP away
    # used to force screening to re-probe every exit.
    asn: str = ""
    isp: str = ""
    reverse_dns: str = ""
    #: ``residential`` / ``mobile`` / ``datacenter`` / ``unknown``.
    #: Computed by ``proxy.screening.classify_network_type`` (not here) so the
    #: resolver stays free of classification policy.
    network_type: str = "unknown"
    is_proxy: bool = False
    is_vpn: bool = False
    is_hosting: bool = False
    #: How many independent intel sources agreed on this answer (1 = primary).
    intel_sources: int = 1
    #: True when a second source disagreed on the exit identity.
    intel_conflict: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Legacy dict shape consumed by ``build_browser_environment``.

        Kept byte-compatible with the old ``_normalize_geo_response`` output so
        existing persisted identity contexts and callers keep working.  The
        intelligence fields are additive: a consumer that only reads
        ``country``/``timezone``/``org`` is unaffected.
        """
        return {
            "ip": self.ip,
            "country": self.country,
            "region": self.region,
            "city": self.city,
            "timezone": self.timezone,
            "org": self.org,
            "asn": self.asn,
            "isp": self.isp,
            "reverse_dns": self.reverse_dns,
            "network_type": self.network_type,
            "is_proxy": self.is_proxy,
            "is_vpn": self.is_vpn,
            "is_hosting": self.is_hosting,
            "intel_sources": self.intel_sources,
            "intel_conflict": self.intel_conflict,
        }

    @property
    def known(self) -> bool:
        return bool(self.country or self.timezone)

    def with_source(self, source: str) -> "ProxyGeo":
        return replace(self, source=source)


_EMPTY = ProxyGeo()


def _gateway_memo_usable(geo: "ProxyGeo", code: str, need_timezone: bool) -> bool:
    """Whether a session-stripped gateway memo may answer ``resolve``.

    A country hint must match the memo's country; a caller that needs a clock
    only accepts a memo that actually carries a timezone.
    """
    if not geo.known:
        return False
    if code and geo.country != code:
        return False
    return bool(geo.timezone) or not need_timezone


#: ``AS`` prefix followed by digits, as it appears at the start of ipinfo's
#: ``org`` field (``"AS15169 Google LLC"``) and as a bare number in ipwho's
#: ``connection.asn``. Screening compares ASNs for stability, so the canonical
#: shape is the ``AS<digits>`` string and never a bare number.
_ASN_IN_ORG_RE = re.compile(r"^\s*(AS\d+)\b", re.IGNORECASE)
_ASN_BARE_RE = re.compile(r"^\s*(\d+)\s*$")


def _extract_asn(data: Mapping[str, Any]) -> str:
    """Return ``AS<digits>`` from any of the three providers' field names."""
    if _NATIVE_EXTRACT_ASN is not None and isinstance(data, dict):
        try:
            return str(_NATIVE_EXTRACT_ASN(data))
        except TypeError:
            pass
    connection = data.get("connection")
    candidates: list[Any] = []
    if isinstance(connection, Mapping):
        candidates.extend([connection.get("asn"), connection.get("as")])
    candidates.extend([data.get("asn"), data.get("as"), data.get("org")])
    for value in candidates:
        text = str(value or "").strip()
        if not text:
            continue
        match = _ASN_IN_ORG_RE.match(text)
        if match:
            return match.group(1).upper()
        bare = _ASN_BARE_RE.match(text)
        if bare:
            return f"AS{bare.group(1)}"
    return ""


def _extract_privacy_flags(data: Mapping[str, Any]) -> tuple[bool, bool, bool]:
    """Return ``(is_proxy, is_vpn, is_hosting)`` from provider privacy blocks.

    ipapi.co nests them under ``security``; ipwho.is under ``security`` too but
    only on paid plans; ipinfo uses ``privacy``. A top-level boolean is also
    accepted because some mirrors inline them. Absence means *unknown*, which
    is not the same as *clean* -- screening treats the two differently.
    """
    blocks = []
    for key in ("privacy", "security"):
        block = data.get(key)
        if isinstance(block, Mapping):
            blocks.append(block)
    blocks.append(data)

    def flag(name: str) -> bool:
        return any(block.get(name) is True for block in blocks)

    return flag("proxy"), flag("vpn"), flag("hosting")


def _extract_country_code(data: Mapping[str, Any]) -> str:
    """Return an ISO-3166 alpha-2 country code, or ``""`` when there is none.

    Why this is not just ``data.get("country")``
    --------------------------------------------
    The ``country`` field means different things per provider. ipinfo.io and
    ipapi.co put the alpha-2 **code** there, but ipwho.is puts the full
    **name**::

        {"country": "Philippines", "country_code": "PH", ...}

    Reading ``country`` first therefore wrote a country *name* into
    :attr:`ProxyGeo.country`, and every consumer of that field compares it
    against a code:

    * ``browser_fingerprint_pool.locale_profile_key_from_geo`` looks it up in
      ``COUNTRY_LOCALE_PROFILE_MAP`` (keyed on ISO codes) and silently falls
      back to the **US** locale profile — no error, no log line;
    * the protocol lane compares it against ``infer_region``'s hint.

    Measured 2026-09-13 through a Philippine exit: ``country="PHILIPPINES"``
    produced ``locale_profile="us"`` next to ``timezone="Asia/Manila"`` — a
    browser claiming US English while its clock reads UTC+8. This was not
    PH-specific: ipwho.is sits second in :data:`GEO_ENDPOINTS` and always
    carries a timezone, so when ``need_timezone`` is set (the browser lane
    always sets it) it is the answer that gets returned for **every** country.

    Invariant: this field is an alpha-2 code or empty. A name is *not*
    translated — ``phone_proxy.COUNTRY_NAME_TO_ISO`` looks like a fit but is
    scoped to SMS-provider ``country_name`` values (18 entries: it has
    Philippines and Japan but not Vietnam, Germany, Singapore, Canada…), so
    reusing it would silently break exactly the markets this tool registers in.
    A name is therefore dropped and logged, and :func:`probe_exit_geo` then
    keeps the code an earlier endpoint already measured.
    """
    rejected = ""
    for field_name in ("country_code", "countryCode", "country"):
        raw = str(data.get(field_name) or "").strip()
        if not raw:
            continue
        if len(raw) == 2 and raw.isalpha():
            return raw.upper()
        rejected = rejected or raw
    if rejected:
        # Loud on purpose: the failure this guards against was completely
        # silent.  A non-empty country that is not a code means the answer is
        # about to be discarded, and the caller will fall back to the default
        # (US) locale profile.
        logger.warning(
            "geo answer carried a country that is not an ISO alpha-2 code (%r); "
            "ignoring it — the locale profile lookup is keyed on codes",
            rejected,
        )
    return ""


def _normalize_geo_fields(data: Any) -> tuple[Any, ...] | None:
    if _NATIVE_NORMALIZE_GEO_FIELDS is not None and isinstance(data, (dict, str)):
        try:
            out = _NATIVE_NORMALIZE_GEO_FIELDS(data)
            if isinstance(out, tuple) and len(out) == 13:
                return out
        except TypeError:
            pass
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except (ValueError, TypeError):
            return None
    if not isinstance(data, Mapping):
        return None

    def truthy(value: Any) -> bool:
        return bool(value)

    def str_or_empty(value: Any) -> str:
        if not truthy(value):
            return ""
        if value is True:
            return "True"
        return str(value)

    def first_truthy(*values: Any) -> Any:
        for value in values:
            if truthy(value):
                return value
        return None

    timezone = data.get("timezone")
    if isinstance(timezone, Mapping):
        timezone = first_truthy(timezone.get("id"), timezone.get("name"))
    timezone_text = str_or_empty(timezone).strip()

    country = ""
    rejected = ""
    for field_name in ("country_code", "countryCode", "country"):
        trimmed = str_or_empty(data.get(field_name)).strip()
        if not trimmed:
            continue
        if len(trimmed) == 2 and trimmed.isalpha():
            country = trimmed.upper()
            rejected = ""
            break
        if not rejected:
            rejected = trimmed

    connection = data.get("connection")
    if not isinstance(connection, Mapping):
        connection = None
    org = first_truthy(data.get("org"), data.get("isp"))
    if not org and connection is not None:
        org = connection.get("org")
    isp = first_truthy(data.get("isp"))
    if not isp and connection is not None:
        isp = connection.get("isp")

    blocks: list[Mapping[str, Any]] = []
    privacy = data.get("privacy")
    if isinstance(privacy, Mapping):
        blocks.append(privacy)
    security = data.get("security")
    if isinstance(security, Mapping):
        blocks.append(security)
    blocks.append(data)

    def flag(name: str) -> bool:
        return any(block.get(name) is True for block in blocks)

    return (
        str_or_empty(first_truthy(data.get("ip"), data.get("query"))),
        country,
        rejected,
        str_or_empty(first_truthy(data.get("region"), data.get("regionName"))),
        str_or_empty(data.get("city")),
        timezone_text,
        str_or_empty(org),
        _extract_asn(data),
        str_or_empty(isp),
        str_or_empty(data.get("hostname")).strip().lower(),
        flag("proxy"),
        flag("vpn"),
        flag("hosting"),
    )


def _proxy_geo_from_fields(native_fields: tuple[Any, ...]) -> ProxyGeo:
    (
        ip,
        country,
        rejected,
        region,
        city,
        timezone,
        org,
        asn,
        isp,
        reverse_dns,
        is_proxy,
        is_vpn,
        is_hosting,
    ) = native_fields
    if rejected:
        logger.warning(
            "geo answer carried a country that is not an ISO alpha-2 code (%r); "
            "ignoring it — the locale profile lookup is keyed on codes",
            rejected,
        )
    return ProxyGeo(
        ip=ip,
        country=country,
        region=region,
        city=city,
        timezone=timezone,
        org=org,
        source="probe",
        asn=asn,
        isp=isp,
        reverse_dns=reverse_dns,
        is_proxy=is_proxy,
        is_vpn=is_vpn,
        is_hosting=is_hosting,
    )


def normalize_geo_response(data: Any) -> ProxyGeo:
    """Normalize ipinfo / ipapi / ipwho.is JSON into a :class:`ProxyGeo`.

    Accepts the three providers' slightly different field names and returns the
    empty geo for anything unusable.
    """
    if not isinstance(data, Mapping):
        return _EMPTY
    native_fields = _normalize_geo_fields(data)
    if native_fields is not None:
        return _proxy_geo_from_fields(native_fields)
    timezone = data.get("timezone")
    if isinstance(timezone, Mapping):
        timezone = timezone.get("id") or timezone.get("name")
    country = _extract_country_code(data)
    org = data.get("org") or data.get("isp")
    if not org and isinstance(data.get("connection"), Mapping):
        org = data["connection"].get("org")
    connection = data.get("connection")
    isp = data.get("isp")
    if not isp and isinstance(connection, Mapping):
        isp = connection.get("isp")
    is_proxy, is_vpn, is_hosting = _extract_privacy_flags(data)
    return ProxyGeo(
        ip=str(data.get("ip") or data.get("query") or ""),
        country=country,
        region=str(data.get("region") or data.get("regionName") or ""),
        city=str(data.get("city") or ""),
        timezone=str(timezone or "").strip(),
        org=str(org or ""),
        source="probe",
        asn=_extract_asn(data),
        isp=str(isp or ""),
        reverse_dns=str(data.get("hostname") or "").strip().lower(),
        is_proxy=is_proxy,
        is_vpn=is_vpn,
        is_hosting=is_hosting,
    )


def _parse_trace_fields(text: str) -> tuple[str, str] | None:
    if _NATIVE_PARSE_TRACE_FIELDS is not None and (text is None or isinstance(text, str)):
        return _NATIVE_PARSE_TRACE_FIELDS(text)
    body = str(text or "")
    loc = _LOC_RE.search(body)
    if not loc:
        return None
    ip_match = _TRACE_IP_RE.search(body)
    return str(ip_match.group(1) if ip_match else ""), str(loc.group(1)).strip().upper()


def _parse_trace(text: str) -> ProxyGeo:
    """Parse ``cloudflare.com/cdn-cgi/trace`` plain text."""
    fields = _parse_trace_fields(text)
    if fields is None:
        return _EMPTY
    return ProxyGeo(ip=fields[0], country=fields[1], source="probe")


def _http_get(url: str, proxy: str, timeout: float) -> tuple[int, str]:
    """GET ``url`` through ``proxy``. Returns ``(status, body)``.

    ``curl_cffi`` is preferred (handles socks5 + TLS impersonation); plain
    ``urllib`` is the fallback for http/https proxies.
    """
    try:
        from curl_cffi.requests import get as cffi_get

        response = cffi_get(
            url,
            proxy=proxy or None,
            impersonate="chrome",
            timeout=timeout,
            headers={"User-Agent": CHROME_UA, "Accept": "*/*"},
        )
        return int(response.status_code or 0), str(response.text or "")
    except Exception as exc:
        last = f"curl_cffi:{type(exc).__name__}: {exc}"
    try:
        import urllib.request

        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})
        opener = urllib.request.build_opener(handler)
        request = urllib.request.Request(url, headers={"User-Agent": CHROME_UA, "Accept": "*/*"})
        with opener.open(request, timeout=timeout) as response:
            return int(response.status or 0), response.read().decode("utf-8", "replace")
    except Exception as exc:
        logger.debug("geo probe failed (%s): urllib:%s", url, exc)
    logger.debug("geo probe failed (%s): %s", url, last)
    return 0, ""


def probe_exit_geo(
    proxy: str | None,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    endpoints: tuple[tuple[str, str], ...] | None = None,
    need_timezone: bool = False,
) -> ProxyGeo:
    """Measure a proxy's exit geo. Never raises; returns empty geo on miss.

    Walks :data:`GEO_ENDPOINTS` in order and returns the first usable answer.
    When ``need_timezone`` is set a country-only answer (e.g. from the
    ``cdn-cgi/trace`` endpoint) is kept as a fallback but the walk continues
    looking for a richer document.
    """
    if not proxy:
        return _EMPTY
    best = _EMPTY
    for url, kind in endpoints or GEO_ENDPOINTS:
        try:
            status, body = _http_get(url, proxy, timeout)
        except Exception:
            continue
        if status != 200 or not body:
            continue
        geo = _parse_trace(body) if kind == "trace" else _parse_json(body)
        if not geo.known:
            continue
        if geo.timezone or not need_timezone:
            if not geo.country and best.country:
                # A richer document can carry a clock but no usable country
                # code.  Returning it as-is would erase the code an earlier
                # endpoint already measured, and the caller needs *both*: the
                # country picks the locale profile, the timezone sets the
                # clock.  Losing only the country is how a browser ends up
                # speaking the default (US) English next to a UTC+8 clock.
                geo = replace(geo, country=best.country)
            return geo
        if best.country == "":
            best = geo
    return best


def _parse_json(body: str) -> ProxyGeo:
    if isinstance(body, str) and _NATIVE_NORMALIZE_GEO_FIELDS is not None:
        native_fields = _normalize_geo_fields(body)
        return _proxy_geo_from_fields(native_fields) if native_fields is not None else _EMPTY
    try:
        return normalize_geo_response(json.loads(body))
    except (ValueError, TypeError):
        return _EMPTY


@dataclass
class _CacheEntry:
    geo: ProxyGeo
    expires: float


@dataclass
class GeoResolver:
    """Resolve a proxy's exit country/timezone with one shared cache.

    Usage::

        resolver = shared_geo_resolver()
        geo = resolver.resolve(proxy, hint=infer_region(proxy))
        geo.country  # "JP"
    """

    timeout: float = DEFAULT_TIMEOUT
    enabled: bool = True
    verify_hint: bool = False
    positive_ttl: float = POSITIVE_TTL
    negative_ttl: float = NEGATIVE_TTL
    endpoints: tuple[tuple[str, str], ...] = GEO_ENDPOINTS
    # Injection seam: a caller (or a test) can swap the network probe without
    # losing the shared cache.  Signature is ``(proxy, *, timeout, endpoints,
    # need_timezone) -> ProxyGeo``.
    probe: Callable[..., "ProxyGeo"] | None = None
    #: Upper bound on cached exits.  Eviction used to happen only when the
    #: *same* proxy was resolved again, so a rotation-heavy run kept every exit
    #: it had ever measured for the life of the process.  The pool sizes in this
    #: repo are in the hundreds, so this bound is comfortably above a healthy
    #: working set and still finite.
    max_entries: int = MAX_CACHE_ENTRIES
    #: Reuse a verified country hint across rotated sticky sessions on the same
    #: gateway+region when the gateway has already confirmed it honors its hint.
    gateway_verify_cache: bool = True
    _cache: dict[str, _CacheEntry] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _inflight: dict[str, threading.Event] = field(default_factory=dict, repr=False)

    def _acquire_gateway_verify_slot(
        self, gw_key: str, code: str, need_timezone: bool, wait_timeout: float
    ) -> tuple[ProxyGeo | None, threading.Event | None]:
        """Return cached gateway geo or claim the in-flight probe slot."""
        wait_event: threading.Event | None = None
        own_event: threading.Event | None = None
        now = time.time()
        with self._lock:
            entry = self._cache.get(gw_key)
            if entry is not None:
                if entry.expires > now:
                    if _gateway_memo_usable(entry.geo, code, need_timezone):
                        return entry.geo, None
                else:
                    self._cache.pop(gw_key, None)
            wait_event = self._inflight.get(gw_key)
            if wait_event is None:
                own_event = threading.Event()
                self._inflight[gw_key] = own_event
        if wait_event is not None:
            wait_event.wait(timeout=wait_timeout)
            gw_cached = self._read(gw_key)
            if gw_cached is not None and _gateway_memo_usable(gw_cached, code, need_timezone):
                return gw_cached, None
        return None, own_event

    def _release_gateway_verify_slot(self, gw_key: str, own_event: threading.Event | None) -> None:
        if own_event is None:
            return
        with self._lock:
            if self._inflight.get(gw_key) is own_event:
                self._inflight.pop(gw_key, None)
        own_event.set()

    def resolve(
        self,
        proxy: str | None,
        *,
        hint: str = "",
        verify_hint: bool | None = None,
        need_timezone: bool = False,
        timeout: float | None = None,
        probe: Callable[..., "ProxyGeo"] | None = None,
    ) -> ProxyGeo:
        """Return the exit geo for ``proxy``.

        ``hint`` is a country already derived from the credential template; it
        short-circuits the probe unless ``verify_hint`` is on. An empty hint
        always probes.
        """
        if not self.enabled or not proxy:
            return _EMPTY
        key = self._cache_key(proxy)
        want_verify = self.verify_hint if verify_hint is None else verify_hint
        code = str(hint or "").strip().upper()

        cached = self._read(key)
        # A country-only answer does not satisfy a caller that needs a clock.
        # Without this check the first (country-only) writer wins the cache and
        # every later timezone request is served an answer with no timezone —
        # which is how a browser ends up with the right country and the wrong
        # local time.
        if cached is not None and (cached.timezone or not need_timezone):
            return cached.with_source("cache")

        gw_key = ""
        gw_event: threading.Event | None = None
        # The gateway memo also covers rotated sticky sessions that carry no
        # region token (or need a timezone): keying on the full URL made every
        # rotation a cache miss and re-ran the whole endpoint list per attempt
        # (2026-12-28 scan X2).
        if self.gateway_verify_cache and (need_timezone or (want_verify and code)):
            gw_key = self._cache_key(proxy, gateway=True)
            if gw_key and gw_key != key:
                wait_s = max(1.0, (self.timeout if timeout is None else float(timeout)) * 3.0)
                gw_cached, gw_event = self._acquire_gateway_verify_slot(gw_key, code, need_timezone, wait_s)
                if gw_cached is not None:
                    return gw_cached.with_source("cache")

        try:
            geo = _EMPTY
            if want_verify or not code or need_timezone:
                geo = self._probe(key, timeout, probe, need_timezone)
                if geo.known and code and geo.country and geo.country != code:
                    logger.warning(
                        "proxy exit %s: template hint %s disagrees with measured %s (measured wins)",
                        key,
                        code,
                        geo.country,
                    )
            if not geo.known and cached is not None and cached.known:
                # A fresh miss must not erase an answer we already had.
                geo = cached
            if not geo.known and code:
                geo = ProxyGeo(country=code, source="hint")
            if cached is not None and cached.known:
                # Re-probing to find a timezone must not drop fields the previous
                # answer supplied; merge field-by-field.  The intelligence fields
                # follow the same rule: a country-only re-probe must not erase the
                # ASN that the first (richer) answer measured.
                geo = ProxyGeo(
                    ip=geo.ip or cached.ip,
                    country=geo.country or cached.country,
                    region=geo.region or cached.region,
                    city=geo.city or cached.city,
                    timezone=geo.timezone or cached.timezone,
                    org=geo.org or cached.org,
                    source=geo.source,
                    asn=geo.asn or cached.asn,
                    isp=geo.isp or cached.isp,
                    reverse_dns=geo.reverse_dns or cached.reverse_dns,
                    network_type=(geo.network_type if geo.network_type != "unknown" else cached.network_type),
                    is_proxy=geo.is_proxy or cached.is_proxy,
                    is_vpn=geo.is_vpn or cached.is_vpn,
                    is_hosting=geo.is_hosting or cached.is_hosting,
                    intel_sources=max(geo.intel_sources, cached.intel_sources),
                    intel_conflict=geo.intel_conflict or cached.intel_conflict,
                )
            self._write(key, geo)
            if gw_key and gw_key != key and geo.known and (not code or geo.country == code):
                # Cache under the session-stripped gateway key so rotated sticky
                # sessions skip redundant probes without conflating exit IPs:
                # country + timezone only, never the session's ``ip``.
                self._write(gw_key, ProxyGeo(country=geo.country, timezone=geo.timezone, source="probe"))
            return geo
        finally:
            if gw_key:
                self._release_gateway_verify_slot(gw_key, gw_event)

    def _probe(
        self,
        key: str,
        timeout: float | None,
        probe: Callable[..., "ProxyGeo"] | None,
        need_timezone: bool,
    ) -> ProxyGeo:
        """Run the probe callable, swallowing *anything* it raises.

        The built-in probe never raises, but an injected one (a test seam, or a
        caller's legacy function) may. Geo is advisory: a raising probe must
        degrade to "unknown", never break registration.
        """
        probe_fn = probe or self.probe or probe_exit_geo
        try:
            return probe_fn(
                key,
                timeout=self.timeout if timeout is None else float(timeout),
                endpoints=self.endpoints,
                need_timezone=need_timezone,
            )
        except Exception as exc:
            logger.debug("geo probe raised for %s: %s", key, exc)
            return _EMPTY

    def cached(self, proxy: str | None) -> "ProxyGeo | None":
        """Return a cached geo without ever touching the network.

        Launch paths (a browser session being created) must not block on a geo
        probe, but they still want an answer if an upstream stage — the payment
        preflight, the orchestrator — already measured this egress.
        """
        if not proxy:
            return None
        return self._read(self._cache_key(proxy))

    def remember(self, proxy: str | None, geo: "ProxyGeo", *, gateway_hint: str = "") -> None:
        """Store an externally measured geo in the shared cache.

        This is the fix for the discarded measurement: the payment preflight
        already probes the real egress country to gate checkout, and used to
        throw that answer away — the fingerprint pool then guessed the country
        again from the credential template and could disagree with it. Writing
        it through the shared cache is what makes the two agree.

        Merges field-by-field so a later, thinner measurement (country-only)
        never blanks a richer one (country + timezone + org). When
        ``gateway_hint`` matches the measured country, also populates the
        country-only gateway verification cache so rotated sticky sessions on
        the same gateway skip redundant ``cdn-cgi/trace`` probes.
        """
        if not proxy or not isinstance(geo, ProxyGeo) or not geo.known:
            return
        key = self._cache_key(proxy)
        current = self._read(key)
        merged = ProxyGeo(
            ip=(current.ip if current else "") or geo.ip,
            country=(current.country if current else "") or geo.country,
            region=(current.region if current else "") or geo.region,
            city=(current.city if current else "") or geo.city,
            timezone=(current.timezone if current else "") or geo.timezone,
            org=(current.org if current else "") or geo.org,
            source="probe",
            asn=(current.asn if current else "") or geo.asn,
            isp=(current.isp if current else "") or geo.isp,
            reverse_dns=(current.reverse_dns if current else "") or geo.reverse_dns,
            network_type=(
                geo.network_type if geo.network_type != "unknown" else (current.network_type if current else "unknown")
            ),
            is_proxy=bool((current.is_proxy if current else False) or geo.is_proxy),
            is_vpn=bool((current.is_vpn if current else False) or geo.is_vpn),
            is_hosting=bool((current.is_hosting if current else False) or geo.is_hosting),
            intel_sources=max(
                (current.intel_sources if current else 1),
                geo.intel_sources,
            ),
            intel_conflict=bool((current.intel_conflict if current else False) or geo.intel_conflict),
        )
        self._write(key, merged)
        hint_code = str(gateway_hint or "").strip().upper()
        if self.gateway_verify_cache and hint_code and merged.country == hint_code:
            gw_key = self._cache_key(proxy, gateway=True)
            if gw_key and gw_key != key:
                self._write(gw_key, ProxyGeo(country=merged.country, source="probe"))

    def _cache_key(self, proxy: str, *, gateway: bool = False) -> str:
        """Normalize to the canonical URL so all proxy spellings share a cache.

        The old callers cached on the *normalized* URL too, but each kept its
        own dict — one for the browser path, one inside the payment proxy
        state. Sharing the key shape is what lets them share the answer.
        """
        normalized = normalize_proxy_url(proxy)
        if gateway and normalized:
            return strip_session_id(normalized) or normalized
        return normalized or str(proxy or "")

    def _read(self, key: str) -> ProxyGeo | None:
        with self._lock:
            entry = self._cache.get(key)
            if entry is None:
                return None
            if entry.expires <= time.time():
                self._cache.pop(key, None)
                return None
            return entry.geo

    def _write(self, key: str, geo: ProxyGeo) -> None:
        ttl = self.positive_ttl if geo.known else self.negative_ttl
        now = time.time()
        with self._lock:
            if key not in self._cache and len(self._cache) >= self.max_entries:
                self._evict(now)
            self._cache[key] = _CacheEntry(geo=geo, expires=now + ttl)

    def _evict(self, now: float) -> None:
        """Keep the cache bounded; expired entries go before live ones.

        ``_read`` only drops the key it was asked about, so an exit that is
        never resolved again (the normal case under proxy rotation) would
        otherwise stay in memory forever.  ``max_entries`` is small enough that
        the sort only runs on overflow.
        """
        for stale in [key for key, entry in self._cache.items() if entry.expires <= now]:
            del self._cache[stale]
        overflow = len(self._cache) - self.max_entries + 1
        if overflow <= 0:
            return
        oldest = sorted(self._cache, key=lambda key: self._cache[key].expires)[:overflow]
        for key in oldest:
            del self._cache[key]

    def invalidate(self, proxy: str | None = None) -> None:
        with self._lock:
            if proxy is None:
                self._cache.clear()
            else:
                self._cache.pop(self._cache_key(proxy), None)
                self._cache.pop(self._cache_key(proxy, gateway=True), None)


_SHARED: GeoResolver | None = None
_SHARED_LOCK = threading.Lock()


def shared_geo_resolver() -> GeoResolver:
    """Process-wide resolver so every caller shares one geo cache."""
    global _SHARED
    with _SHARED_LOCK:
        if _SHARED is None:
            _SHARED = GeoResolver()
        return _SHARED


def reset_shared_geo_resolver() -> None:
    """Drop the shared resolver (tests only)."""
    global _SHARED
    with _SHARED_LOCK:
        _SHARED = None


def remember_proxy_geo(proxy: str | None, geo: ProxyGeo) -> None:
    """Publish an externally measured geo to the process-wide cache."""
    shared_geo_resolver().remember(proxy, geo)


def resolve_proxy_geo(
    proxy: str | None,
    *,
    hint: str = "",
    timeout: float = DEFAULT_TIMEOUT,
    enabled: bool = True,
    need_timezone: bool = False,
) -> ProxyGeo:
    """Convenience wrapper over :meth:`GeoResolver.resolve`.

    Creates a throwaway resolver when the caller needs non-default settings, so
    the shared cache is only used for the default configuration.
    """
    if not enabled or not proxy:
        return _EMPTY
    shared = shared_geo_resolver()
    if timeout == shared.timeout:
        return shared.resolve(proxy, hint=hint, need_timezone=need_timezone)
    return GeoResolver(timeout=timeout).resolve(proxy, hint=hint, need_timezone=need_timezone)


__all__ = [
    "CHROME_UA",
    "DEFAULT_TIMEOUT",
    "GEO_ENDPOINTS",
    "GeoResolver",
    "NEGATIVE_TTL",
    "POSITIVE_TTL",
    "ProxyGeo",
    "normalize_geo_response",
    "probe_exit_geo",
    "remember_proxy_geo",
    "reset_shared_geo_resolver",
    "resolve_proxy_geo",
    "shared_geo_resolver",
]
