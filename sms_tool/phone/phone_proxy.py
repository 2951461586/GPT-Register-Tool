"""Dynamic proxy helpers for phone registration flows.

The phone-registration path must not buy SMS activations until the selected
OpenAI/auth proxy is known to be usable.  This module keeps the provider
formatting rules in one place: match ``region-XX`` to the phone country, refresh
sticky ``sid-`` values per attempt, auto-detect HTTP vs SOCKS proxy schemes, and
cache short-lived probe results.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from ..kernel.native_loader import load_native_module

_NATIVE_PHONE_PROXY = load_native_module(
    "sms-messaging-rs", "sms_messaging_rs.phone_proxy", "RUST_ANYTHING_UNIT_PHONE_PROXY"
)
_NATIVE_API_URL_FOR_REGION = getattr(_NATIVE_PHONE_PROXY, "_api_url_for_region", None)

import requests

from ..config import CFG
from ..kernel.paths import runtime_file

DEFAULT_PROBE_TTL_SECONDS = 300
DEFAULT_PROBE_TIMEOUT_SECONDS = 6

# SMS-Activate/SMSBower common country ids used by this project and the
# standalone phone protocol.  Unknown ids fall back to configured country_name
# or an already-ISO value.
COUNTRY_ID_TO_ISO = {
    "1": "UA",
    "2": "KZ",
    "4": "PH",
    "6": "ID",
    "12": "US",
    "16": "GB",
    "25": "LA",
    "31": "ZA",
    "33": "CO",
    "38": "GH",
    "39": "AR",
    "41": "CM",
    "66": "PK",
    "73": "BR",
    "117": "PT",
    "151": "CL",
}

COUNTRY_NAME_TO_ISO = {
    "argentina": "AR",
    "brazil": "BR",
    "cameroon": "CM",
    "chile": "CL",
    "colombia": "CO",
    "ghana": "GH",
    "indonesia": "ID",
    "japan": "JP",
    "kazakhstan": "KZ",
    "laos": "LA",
    "pakistan": "PK",
    "philippines": "PH",
    "portugal": "PT",
    "south africa": "ZA",
    "uk": "GB",
    "united kingdom": "GB",
    "united states": "US",
    "usa": "US",
}

_TRANSIENT_CACHE: dict[str, dict[str, Any]] = {}
# Guards ``_TRANSIENT_CACHE`` and the on-disk probe cache file.  Batch
# registration probes proxies from several worker threads concurrently, so the
# in-memory dict and the file write must be serialized.
_CACHE_LOCK = threading.RLock()
_PROBE_INFLIGHT: dict[str, threading.Event] = {}
_SHA256_KEY_RE = re.compile(r"^[0-9a-f]{64}$")


def phone_proxy_cfg() -> dict:
    _raw_cfg: object = CFG.get("phone_reuse")
    cfg: dict = _raw_cfg if isinstance(_raw_cfg, dict) else {}
    _raw_nested: object = cfg.get("proxy")
    nested: dict = _raw_nested if isinstance(_raw_nested, dict) else {}
    merged = dict(nested)
    for key in (
        "proxy",
        "proxies",
        "proxy_template",
        "proxy_api_url",
        "white_api_url",
        "api_url",
        "proxy_match_phone_country",
        "proxy_random_sid",
        "proxy_probe_cache_ttl_seconds",
        "proxy_probe_timeout_seconds",
        "proxy_fallback_regions",
        "proxy_stop_on_unavailable",
    ):
        if key in cfg and key not in merged:
            merged[key] = cfg[key]
    return merged


def normalize_proxy_url(proxy: str | None, default_scheme: str = "http", *, strip_session: bool = False) -> str:
    """Delegate to ``proxy/entry.py`` (single authority since 2026-11-20)."""
    from ..proxy.entry import normalize_proxy_url as _normalize, strip_session_id as _strip_session_id

    normalized = _normalize(proxy, default_scheme=default_scheme)
    return _strip_session_id(normalized) if strip_session and normalized else normalized


def redact_proxy_url(proxy: str | None, empty_placeholder: str = "DIRECT") -> str:
    """Delegate to ``proxy/entry.py``.

    ``empty_placeholder`` keeps its two lane-specific defaults at the call sites
    that chose them (``"DIRECT"`` for PayPal proxy paths, ``""`` for phone
    registration), which is the Rule 19 divergence ADR-0011 recorded.
    """
    from ..proxy.entry import redact_proxy_url as _redact

    return _redact(proxy, empty_placeholder=empty_placeholder)


def redact_proxy_text(value: Any, proxy: str | None = None) -> str:
    """Delegate to ``proxy/entry.py`` (single authority since 2026-11-20)."""
    from ..proxy.entry import redact_proxy_text as _redact

    return _redact(value, proxy)


def _rebuild_proxy_url(parsed: Any, username: str, password: str) -> str:
    from ..proxy.entry import rebuild_proxy_credentials

    return rebuild_proxy_credentials(parsed, username, password)


def match_proxy_region(proxy: str, iso_code: str) -> str:
    """Retarget the exit region while preserving the sticky session id.

    Thin wrapper over the single-authority ``proxy_entry.retarget_region`` after
    normalizing to canonical URL form.
    """
    from ..proxy.entry import retarget_region

    return retarget_region(normalize_proxy_url(proxy), iso_code)


def refresh_proxy_sid(proxy: str) -> str:
    """Refresh the sticky session id (region unchanged).

    Thin wrapper over the single-authority ``proxy_entry.rotate_session``.
    """
    from ..proxy.entry import rotate_session

    normalized = normalize_proxy_url(proxy)
    if not normalized:
        return ""
    return rotate_session(normalized, "")


def phone_country_iso(country: Any = "", provider: str = "", cfg: dict | None = None) -> str:
    value = str(country or "").strip()
    if re.fullmatch(r"[A-Za-z]{2}", value):
        return value.upper()
    if value in COUNTRY_ID_TO_ISO:
        return COUNTRY_ID_TO_ISO[value]
    _raw_cfg: object = cfg
    cfg_map: dict = _raw_cfg if isinstance(_raw_cfg, dict) else {}
    for key in ("country_iso", "iso", "country_code"):
        raw = str(cfg_map.get(key) or "").strip()
        if re.fullmatch(r"[A-Za-z]{2}", raw):
            return raw.upper()
    name = str(cfg_map.get("country_name") or "").strip().lower()
    return COUNTRY_NAME_TO_ISO.get(name, "")


def _configured_proxy_api_url() -> str:
    pcfg = phone_proxy_cfg()
    for key in ("api_url", "proxy_api_url", "white_api_url"):
        value = str(pcfg.get(key) or "").strip()
        if value:
            return value
    _raw_cfg: object = CFG.get("phone_reuse")
    cfg: dict = _raw_cfg if isinstance(_raw_cfg, dict) else {}
    for key in ("proxy_api_url", "white_api_url"):
        value = str(cfg.get(key) or "").strip()
        if value:
            return value
    return ""


def _api_url_for_region(api_url: str, country_iso: str) -> str:
    if _NATIVE_API_URL_FOR_REGION is not None and isinstance(api_url, str) and isinstance(country_iso, str):
        return _NATIVE_API_URL_FOR_REGION(api_url, country_iso)
    api_url = str(api_url or "").strip()
    region = str(country_iso or "").strip().upper()
    if not api_url or not region:
        return api_url
    parsed = urlsplit(api_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if "region" in query:
        query["region"] = region
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
    # Also support template-style URLs.
    return api_url.replace("{region}", region).replace("{REGION}", region)


def fetch_proxy_from_api(api_url: str, country_iso: str = "") -> dict:
    url = _api_url_for_region(api_url, country_iso)
    if not url:
        return {"ok": False, "error": "proxy_api_url_missing"}
    timeout = _probe_timeout_seconds()
    try:
        response = requests.get(url, timeout=timeout, headers={"User-Agent": "Mozilla/5.0 CodexPhoneProxyAPI/1.0"})
        response.raise_for_status()
        text = response.text.strip()
    except Exception as exc:
        return {"ok": False, "api_url": url, "error": f"{type(exc).__name__}: {str(exc)[:240]}"}
    for line in re.split(r"[\r\n]+", text):
        line = line.strip()
        if not line:
            continue
        proxy = normalize_proxy_url(line)
        return {"ok": True, "api_url": url, "proxy": proxy, "raw": line}
    return {"ok": False, "api_url": url, "error": "proxy_api_empty_response", "body": text[:240]}


def configured_base_proxy(explicit_proxy: str | None = None) -> str:
    if explicit_proxy:
        return normalize_proxy_url(str(explicit_proxy).strip())
    pcfg = phone_proxy_cfg()
    for key in ("proxy", "proxy_template"):
        value = str(pcfg.get(key) or "").strip()
        if value:
            return normalize_proxy_url(value)
    proxies = pcfg.get("proxies") or []
    if isinstance(proxies, str):
        proxies = [item.strip() for item in proxies.split(",") if item.strip()]
    if proxies:
        return normalize_proxy_url(str(proxies[0]).strip())
    default_proxy = ((CFG.get("proxy") or {}).get("default") or "").strip()
    return normalize_proxy_url(default_proxy) if default_proxy else ""


def build_phone_proxy(
    base_proxy: str, country_iso: str = "", *, refresh_sid: bool = True, match_region: bool = True
) -> str:
    proxy = normalize_proxy_url(base_proxy)
    if match_region and country_iso:
        proxy = match_proxy_region(proxy, country_iso)
    if refresh_sid:
        proxy = refresh_proxy_sid(proxy)
    return proxy


def _cache_path() -> Path:
    return runtime_file(CFG, "phone_proxy_probe_cache.json")


def _cache_ttl_seconds() -> int:
    pcfg = phone_proxy_cfg()
    try:
        return max(0, int(pcfg.get("proxy_probe_cache_ttl_seconds", DEFAULT_PROBE_TTL_SECONDS) or 0))
    except Exception:
        return DEFAULT_PROBE_TTL_SECONDS


def _prune_probe_cache_entries(entries: dict[str, Any], *, now: float, ttl: int) -> tuple[dict[str, Any], bool]:
    """Keep only SHA-256 keyed, unexpired probe cache entries.

    Legacy unhashed JSON keys embedded raw proxy credentials (``http://user:pass@...``).
    Dropping them on load/save self-heals existing runtime files without touching secrets.
    """
    cleaned: dict[str, Any] = {}
    changed = False
    for key, value in entries.items():
        if not isinstance(key, str) or not _SHA256_KEY_RE.fullmatch(key) or not isinstance(value, dict):
            changed = True
            continue
        ts = float(value.get("ts") or 0)
        if ttl > 0 and now - ts > ttl:
            changed = True
            continue
        cleaned[key] = value
    return cleaned, changed


def _load_probe_cache() -> dict:
    path = _cache_path()
    now = time.time()
    ttl = _cache_ttl_seconds()
    with _CACHE_LOCK:
        disk_dirty = False
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    cleaned, disk_dirty = _prune_probe_cache_entries(data, now=now, ttl=ttl)
                    _TRANSIENT_CACHE.update(cleaned)
            except (OSError, ValueError, TypeError):
                pass
        pruned_mem, mem_dirty = _prune_probe_cache_entries(_TRANSIENT_CACHE, now=now, ttl=ttl)
        if mem_dirty:
            _TRANSIENT_CACHE.clear()
            _TRANSIENT_CACHE.update(pruned_mem)
        if disk_dirty:
            _save_probe_cache()
        return dict(_TRANSIENT_CACHE)


def _save_probe_cache() -> None:
    path = _cache_path()
    now = time.time()
    ttl = _cache_ttl_seconds()
    with _CACHE_LOCK:
        pruned, changed = _prune_probe_cache_entries(_TRANSIENT_CACHE, now=now, ttl=ttl)
        if changed:
            _TRANSIENT_CACHE.clear()
            _TRANSIENT_CACHE.update(pruned)
        temp: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps(_TRANSIENT_CACHE, ensure_ascii=False, indent=2)
            # Atomic replace so concurrent worker probes never observe or leave a
            # half-written cache file.  The temp name is unique per process+call
            # to avoid collisions even if the lock is ever bypassed.
            temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
            temp.write_text(payload, encoding="utf-8")
            os.replace(temp, path)
        except OSError:
            if temp is not None:
                try:
                    temp.unlink()
                except OSError:
                    pass


def _probe_timeout_seconds() -> int:
    pcfg = phone_proxy_cfg()
    try:
        return max(
            3,
            int(
                pcfg.get("proxy_probe_timeout_seconds", DEFAULT_PROBE_TIMEOUT_SECONDS) or DEFAULT_PROBE_TIMEOUT_SECONDS
            ),
        )
    except Exception:
        return DEFAULT_PROBE_TIMEOUT_SECONDS


def _probe_proxy_live(proxy: str, expected_country: str = "") -> dict:
    from ..geo.resolver import GEO_ENDPOINTS, probe_exit_geo, shared_geo_resolver

    timeout = float(_probe_timeout_seconds())
    trace_endpoints = (GEO_ENDPOINTS[0],) if GEO_ENDPOINTS else None
    geo = probe_exit_geo(proxy, timeout=timeout, endpoints=trace_endpoints, need_timezone=False)
    if not geo.country and not geo.ip:
        raise RuntimeError("proxy_trace_probe_failed")
    country_code = str(geo.country or "").upper()
    if expected_country and country_code and country_code != expected_country.upper():
        raise RuntimeError(f"exit_country_mismatch:{country_code}!={expected_country.upper()}")
    shared_geo_resolver().remember(proxy, geo, gateway_hint=expected_country)
    return {"ok": True, "ip": str(geo.ip or ""), "country_code": country_code, "country": country_code}


def _session_hash(proxy: str) -> str:
    return hashlib.sha256(str(proxy or "").encode("utf-8")).hexdigest()


def _materialize_cached_probe(cached: dict[str, Any], proxy: str, gateway: str) -> dict:
    result = dict(cached.get("result") or {})
    if gateway != proxy and cached.get("session_hash") != _session_hash(proxy):
        result["ip"] = ""
    result["proxy"] = proxy
    result["cache"] = True
    return result


def _probe_cache_key(proxy: str, expected_country: str) -> str:
    normalized = normalize_proxy_url(proxy) or proxy
    gateway = normalize_proxy_url(proxy, strip_session=True) or normalized
    # Sticky sessions on one gateway can exit through different IPs/countries.
    # Reusing a gateway-only geo verdict made a newly rotated session inherit
    # the previous session's country. Keep the gateway key for non-sticky
    # proxies, but include the normalized session identity when one exists;
    # credentials never enter the key in plaintext (only its SHA-256 digest).
    identity = gateway
    if normalized != gateway:
        identity = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    raw = json.dumps({"proxy": identity, "expected": str(expected_country or "").upper()}, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _probe_cache_acquire(
    key: str, proxy: str, ttl: int, *, gateway: str = ""
) -> tuple[dict | None, threading.Event | None]:
    """Return a cached probe verdict or claim the in-flight slot for ``key``."""
    resolved_gateway = gateway or normalize_proxy_url(proxy, strip_session=True) or proxy
    for _round in range(2):
        wait_event: threading.Event | None = None
        own_event: threading.Event | None = None
        now = time.time()
        with _CACHE_LOCK:
            cache = _load_probe_cache() if _round == 0 else _TRANSIENT_CACHE
            cached = cache.get(key)
            if isinstance(cached, dict) and now - float(cached.get("ts") or 0) <= ttl:
                return _materialize_cached_probe(cached, proxy, resolved_gateway), None
            wait_event = _PROBE_INFLIGHT.get(key)
            if wait_event is None:
                own_event = threading.Event()
                _PROBE_INFLIGHT[key] = own_event
                return None, own_event
        wait_event.wait(timeout=max(5.0, float(_probe_timeout_seconds()) + 5.0))
        now = time.time()
        with _CACHE_LOCK:
            cached = _TRANSIENT_CACHE.get(key)
            if isinstance(cached, dict) and now - float(cached.get("ts") or 0) <= ttl:
                return _materialize_cached_probe(cached, proxy, resolved_gateway), None
    return None, None


def _probe_cache_release(key: str, own_event: threading.Event | None) -> None:
    if own_event is None:
        return
    with _CACHE_LOCK:
        if _PROBE_INFLIGHT.get(key) is own_event:
            _PROBE_INFLIGHT.pop(key, None)
    own_event.set()


def probe_proxy(proxy: str, expected_country: str = "", *, use_cache: bool = True) -> dict:
    proxy = normalize_proxy_url(proxy)
    if not proxy:
        return {"ok": True, "proxy": "", "scheme": "direct", "cache": False}
    gateway = normalize_proxy_url(proxy, strip_session=True) or proxy
    # Build the key from the full candidate, not the gateway-only value.  A
    # sticky provider can rotate the exit IP while keeping host:port stable;
    # passing ``gateway`` here silently discarded the session-aware keying in
    # ``_probe_cache_key`` and reintroduced cross-session geo reuse.
    key = _probe_cache_key(proxy, expected_country)
    redacted = redact_proxy_url(proxy)
    ttl = _cache_ttl_seconds()
    own_event: threading.Event | None = None
    if use_cache and ttl > 0:
        cached_result, own_event = _probe_cache_acquire(key, proxy, ttl, gateway=gateway)
        if cached_result is not None:
            return cached_result
    try:
        is_sticky = gateway != proxy
        attempt_proxy = proxy
        max_attempts = 2 if is_sticky else 1
        result: dict[str, Any] = {}
        for attempt_idx in range(max_attempts):
            try:
                live = _probe_proxy_live(attempt_proxy, expected_country)
                result = {**live, "proxy": attempt_proxy, "scheme": urlsplit(attempt_proxy).scheme, "cache": False}
                break
            except Exception as exc:
                if attempt_idx + 1 < max_attempts and "exit_country_mismatch:" not in str(exc):
                    rotated = refresh_proxy_sid(attempt_proxy)
                    if rotated and rotated != attempt_proxy:
                        attempt_proxy = rotated
                        continue
                safe_error = redact_proxy_text(f"{type(exc).__name__}: {str(exc)[:240]}")
                result = {
                    "ok": False,
                    "proxy": attempt_proxy,
                    "scheme": urlsplit(attempt_proxy).scheme,
                    "error": safe_error,
                    "cache": False,
                }
        # Only cache failures on static proxies; a single transient sticky-session
        # error must not poison the shared gateway key for other sessions.
        if ttl > 0 and (result.get("ok") or not is_sticky):
            persisted = dict(result)
            persisted["proxy"] = redacted
            with _CACHE_LOCK:
                _TRANSIENT_CACHE[key] = {
                    "ts": time.time(),
                    "session_hash": _session_hash(attempt_proxy),
                    "result": persisted,
                }
                _save_probe_cache()
        return result
    finally:
        _probe_cache_release(key, own_event)


def _best_proxy_probe_error(attempts: list[dict]) -> str:
    if not attempts:
        return "proxy_probe_failed"
    for item in attempts:
        error = str(item.get("error") or "")
        if "forbidden ip" in error.lower() or "403" in error:
            return error
    for item in attempts:
        error = str(item.get("error") or "")
        if error:
            return error
    return "proxy_probe_failed"


def probe_proxy_with_scheme_detection(proxy: str, expected_country: str = "", *, use_cache: bool = True) -> dict:
    proxy = normalize_proxy_url(proxy)
    if not proxy:
        return {"ok": True, "proxy": "", "scheme": "direct"}
    candidates = [proxy]
    if proxy.startswith("socks5h://"):
        # Keep remote-DNS semantics first, then try the local-DNS SOCKS variant
        # before treating a provider's mislabeled endpoint as HTTP CONNECT.
        candidates.append(proxy.replace("socks5h://", "socks5://", 1))
        candidates.append(proxy.replace("socks5h://", "http://", 1))
    elif proxy.startswith("socks5://"):
        candidates.append(proxy.replace("socks5://", "socks5h://", 1))
        candidates.append(proxy.replace("socks5://", "http://", 1))
    elif proxy.startswith("http://"):
        candidates.append(proxy.replace("http://", "socks5h://", 1))
    attempts = []
    for candidate in dict.fromkeys(candidates):
        result = probe_proxy(candidate, expected_country, use_cache=use_cache)
        attempts.append(result)
        if result.get("ok"):
            result["attempts"] = attempts
            return result
    return {
        "ok": False,
        "proxy": candidates[0],
        "scheme": urlsplit(candidates[0]).scheme,
        "attempts": attempts,
        "error": _best_proxy_probe_error(attempts),
    }


def _region_candidates(primary_iso: str, base_proxy: str) -> list[str]:
    primary = str(primary_iso or "").strip().upper()
    pcfg = phone_proxy_cfg()
    configured = pcfg.get("proxy_fallback_regions") or []
    if isinstance(configured, str):
        configured = [item.strip().upper() for item in configured.split(",") if item.strip()]
    found = re.search(r"region-([A-Za-z]{2})", base_proxy or "")
    original = found.group(1).upper() if found else ""
    result = []
    for item in [primary, *configured, original]:
        if item and item not in result:
            result.append(item)
    return result or [""]


def select_phone_proxy(
    explicit_proxy: str | None = None,
    country: Any = "",
    provider: str = "",
    country_cfg: dict | None = None,
    *,
    refresh_sid: bool = True,
    use_cache: bool = True,
    probe: bool = True,
) -> dict:
    pcfg = phone_proxy_cfg()
    country_iso = phone_country_iso(country, provider=provider, cfg=country_cfg)
    api_fetch = {}
    api_url = "" if explicit_proxy else _configured_proxy_api_url()
    if api_url:
        api_fetch = fetch_proxy_from_api(api_url, country_iso)
        base = str(api_fetch.get("proxy") or "") if api_fetch.get("ok") else ""
        if not base:
            return {
                "ok": False,
                "proxy": "",
                "base_proxy": "",
                "country_iso": country_iso,
                "attempts": [],
                "error": api_fetch.get("error", "proxy_api_failed"),
                "api": api_fetch,
            }
    else:
        base = configured_base_proxy(explicit_proxy)
    if not base:
        return {"ok": True, "proxy": "", "base_proxy": "", "country_iso": country_iso, "attempts": [], "direct": True}
    match_region = bool(pcfg.get("proxy_match_phone_country", True))
    dynamic_session = normalize_proxy_url(base, strip_session=True) != base
    random_sid = refresh_sid and (bool(pcfg.get("proxy_random_sid", True)) or dynamic_session)
    attempts = []
    for region in _region_candidates(country_iso, base):
        candidate = build_phone_proxy(base, region, refresh_sid=random_sid, match_region=match_region)
        if not probe:
            return {
                "ok": True,
                "proxy": candidate,
                "base_proxy": base,
                "country_iso": country_iso,
                "region": region,
                "attempts": [],
            }
        checked = probe_proxy_with_scheme_detection(
            candidate, region if match_region and region else "", use_cache=use_cache
        )
        checked["region"] = region
        attempts.append(checked)
        if checked.get("ok"):
            return {
                "ok": True,
                "proxy": checked.get("proxy") or candidate,
                "base_proxy": base,
                "country_iso": country_iso,
                "region": region,
                "attempts": attempts,
                "ip": checked.get("ip", ""),
                "country_code": checked.get("country_code", ""),
                "api": api_fetch,
            }
    return {
        "ok": False,
        "proxy": "",
        "base_proxy": base,
        "country_iso": country_iso,
        "attempts": attempts,
        "error": attempts[-1].get("error", "phone_proxy_unavailable") if attempts else "phone_proxy_unavailable",
        "api": api_fetch,
    }


def apply_proxy_to_session(session: Any, proxy: str) -> None:
    if not session or not proxy:
        return
    try:
        session.proxies = {"http": proxy, "https": proxy}
    except Exception:
        pass


def looks_like_proxy_error(error: Any) -> bool:
    text = str(error or "").lower()
    return any(
        marker in text
        for marker in (
            "proxyerror",
            "proxy error",
            "unable to connect to proxy",
            "tunnel connection failed",
            "forbidden ip",
            "socks",
            "connecttimeout",
            "connection refused",
            "failed to establish a new connection",
        )
    )
