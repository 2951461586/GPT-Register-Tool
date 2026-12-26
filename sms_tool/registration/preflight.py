"""Registration network preflight: proxy scheme detection and auth-edge checks."""

import logging
import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from typing import Any, Mapping

from ..transport.auth_headers import (
    CURL_CFFI_MAX_MINOR,
    CURL_CFFI_MIN_MINOR,
    auth_fingerprint_capabilities,
    auth_impersonate,
    curl_cffi_capabilities,
    current_auth_fingerprint,
    openai_auth_headers,
    set_auth_fingerprint,
)
from ..config import CFG
from ..transport import endpoints
from ..transport.tls_fingerprint import apply_to_session as _apply_tls_fingerprint
from ..transport.http_client import request_with_retry
from ..kernel.transport import TRANSPORT_ERRORS
from ..accounts.account_liveness import CODEX_USAGE_URL
from ..phone.phone_proxy import refresh_proxy_sid
from ..proxy.entry import normalize_proxy_url, parse_proxy, redact_proxy_url, strip_session_id
from ..proxy.edge_probe import BLOCKED, classify_edge_response
from ..sentinel.bundle import sentinel_version

# ``auto`` keeps the historical mislabeled-provider correction; ``off`` pins the
# declared scheme so a transient socks5 outage cannot change the transport.
_SCHEME_FALLBACK_MODES = ("auto", "off")

logger = logging.getLogger(__name__)

# ``browser`` uses the entry page a real browser navigates to
# (``chatgpt.com/auth/login?next=%2F``).  ``legacy`` restores the historical
# probe of ``auth.openai.com/log-in``, which packet captures show a browser
# never requests outside an in-flow authorize redirect -- i.e. a pure protocol
# fingerprint (see ``wangshen233/core/openai_auth.py:154``).  Kept switchable so
# the endpoint change can be A/B'd on a live batch instead of assumed.
_PREFLIGHT_LOGIN_PAGES = ("browser", "legacy")
#: The stable machine-readable marker ``commands/registration`` keys its
#: skip-the-host guard on.  Defined here next to the classifier that raises it.
CLOUDFLARE_CHALLENGE_MARKER = "cloudflare_challenge"


def _sentinel_frame_version() -> str:
    """Compatibility seam backed by the pinned Sentinel bundle."""
    return sentinel_version()


def _chat_base() -> str:
    return str((CFG.get("chatgpt") or {}).get("chat_base_url") or endpoints.CHATGPT_BASE).rstrip("/")


def _proxy_scheme_fallback_mode(cfg=None) -> str:
    source = cfg if isinstance(cfg, Mapping) else CFG
    _raw_registration: object = source.get("registration")
    registration = _raw_registration if isinstance(_raw_registration, Mapping) else {}
    mode = str(registration.get("proxy_scheme_fallback") or "auto").strip().lower()
    return mode if mode in _SCHEME_FALLBACK_MODES else "auto"


def _preflight_login_page(cfg=None) -> str:
    """Which login entry the preflight probes: ``browser`` (default) or ``legacy``.

    ``registration.preflight_login_page``.  Default ``browser`` because a real
    browser only ever reaches ``auth.openai.com/log-in`` by following an
    in-flow ``authorize`` redirect; requesting it standalone is a protocol
    fingerprint.  The legacy endpoint stays reachable for the controlled A/B
    the change still owes (see ``docs/current/protocol-registration.md``).
    """
    source = cfg if isinstance(cfg, Mapping) else CFG
    _raw_registration: object = source.get("registration")
    registration = _raw_registration if isinstance(_raw_registration, Mapping) else {}
    mode = str(registration.get("preflight_login_page") or "browser").strip().lower()
    return mode if mode in _PREFLIGHT_LOGIN_PAGES else "browser"


def _with_proxy_scheme(proxy: str, scheme: str) -> str:
    """Re-render a proxy URL under a different scheme without string surgery."""
    from ..proxy.entry import parse_proxy, proxy_to_url

    entry = parse_proxy(proxy)
    return proxy_to_url(replace(entry, scheme=scheme)) if entry is not None else ""


def _transport_session():
    """The configured protocol transport (``curl_cffi`` by default).

    Function-local import on purpose: ``registration -> sms_tool`` is a
    frozen module-level pair count (``scripts/import_layer_ratchet.py``), and
    the preflight is the only registration module that needs the selector.
    """
    from ..transport import http_backend

    return http_backend.new_session()


def _proxy_scheme_reachable(candidate: str, url: str) -> bool:
    session = _transport_session()
    _apply_tls_fingerprint(session)
    try:
        session.trust_env = False
    except Exception:  # broad-except: compat
        pass
    session.proxies = {"http": candidate, "https": candidate}
    try:
        # One transient reset on an otherwise healthy socks5 endpoint used to
        # answer "unreachable" and trigger a scheme downgrade to http:// for the
        # whole run.  Retry the transport before declaring the scheme wrong.
        request_with_retry(session, "get", url, timeout=15, impersonate=auth_impersonate(), label="proxy scheme probe")
        return True
    except TRANSPORT_ERRORS:
        # Only a transport failure means "this scheme cannot reach the endpoint".
        # A defect in the probe itself must propagate: it is not evidence about the
        # proxy, and the previous broad handler turned it into a scheme downgrade.
        return False
    finally:
        try:
            session.close()
        except Exception:  # broad-except: compat
            pass


_SCHEME_CACHE_LOCK = threading.Lock()
_SCHEME_CACHE: dict[tuple[str, str, int, str], tuple[float, str]] = {}
_ORIG_PROXY_SCHEME_REACHABLE = _proxy_scheme_reachable


def _scheme_cache_key(proxy: str, fallback_mode: str) -> tuple[str, str, int, str] | None:
    entry = parse_proxy(proxy)
    if entry is None:
        return None
    return (entry.scheme.lower(), entry.host.lower(), int(entry.port or 0), fallback_mode)


def clear_scheme_cache() -> None:
    with _SCHEME_CACHE_LOCK:
        _SCHEME_CACHE.clear()


def invalidate_scheme_cache(proxy: str | None = None) -> None:
    if not proxy:
        clear_scheme_cache()
        return
    entry = parse_proxy(proxy)
    if entry is None:
        return
    host = entry.host.lower()
    port = int(entry.port or 0)
    with _SCHEME_CACHE_LOCK:
        for key in [k for k in _SCHEME_CACHE if k[1] == host and k[2] == port]:
            _SCHEME_CACHE.pop(key, None)


def _remember_proxy_scheme(proxy: str, resolved_scheme: str, *, cfg=None) -> None:
    ttl = _preflight_cache_ttl(cfg)
    if ttl <= 0.0:
        return
    key = _scheme_cache_key(proxy, _proxy_scheme_fallback_mode(cfg))
    if key is None:
        return
    with _SCHEME_CACHE_LOCK:
        _SCHEME_CACHE[key] = (time.monotonic() + ttl, resolved_scheme)


def _resolve_proxy_scheme(proxy, *, cfg=None, use_cache: bool | None = None):
    """Confirm the declared proxy scheme, correcting a mislabeled one only when allowed.

    Providers routinely hand out ``socks5h://`` URLs that are really HTTP
    CONNECT endpoints, so the correction stays available. But swapping the
    transport because of a transient socks5 outage is not the same thing as
    fixing a mislabeled endpoint: the swap is announced, it is verified against
    the real auth edge over TLS rather than a plaintext geo lookup, and
    ``registration.proxy_scheme_fallback=off`` pins the declared scheme.
    """
    candidate = normalize_proxy_url(proxy)
    if not candidate or not candidate.startswith(("socks5h://", "socks5://")):
        return candidate
    fallback_mode = _proxy_scheme_fallback_mode(cfg)
    cache_ttl = _preflight_cache_ttl(cfg)
    cache_enabled = cache_ttl > 0.0 and (
        use_cache is True
        or (
            use_cache is None
            and _proxy_scheme_reachable is _ORIG_PROXY_SCHEME_REACHABLE
            and _transport_session is _ORIG_TRANSPORT_SESSION
            and request_with_retry is _ORIG_REQUEST_WITH_RETRY
        )
    )
    cache_key = _scheme_cache_key(candidate, fallback_mode) if cache_enabled else None
    if cache_key is not None:
        now = time.monotonic()
        with _SCHEME_CACHE_LOCK:
            cached = _SCHEME_CACHE.get(cache_key)
        if cached is not None and cached[0] > now:
            cached_scheme = cached[1]
            return (
                candidate
                if cached_scheme == cache_key[0]
                else (_with_proxy_scheme(candidate, cached_scheme) or candidate)
            )
    probe_url = f"{_chat_base()}/robots.txt"
    if _proxy_scheme_reachable(candidate, probe_url):
        if cache_key is not None:
            with _SCHEME_CACHE_LOCK:
                _SCHEME_CACHE[cache_key] = (time.monotonic() + cache_ttl, cache_key[0])
        return candidate
    label = redact_proxy_url(candidate)
    if fallback_mode == "off":
        print(
            f"[!] Proxy {label} failed the socks5 scheme check; keeping the declared "
            "scheme (registration.proxy_scheme_fallback=off)"
        )
        return candidate
    http_candidate = _with_proxy_scheme(candidate, "http")
    if http_candidate and _proxy_scheme_reachable(http_candidate, probe_url):
        if cache_key is not None:
            with _SCHEME_CACHE_LOCK:
                _SCHEME_CACHE[cache_key] = (time.monotonic() + cache_ttl, "http")
        print(
            f"[!] Proxy {label} does not answer as socks5 but does as an HTTP CONNECT "
            "proxy; downgrading the scheme to http:// for this run"
        )
        return http_candidate
    print(f"[!] Warning: proxy {label} failed the connectivity test as both socks5 and http")
    return candidate


_PREFLIGHT_CACHE_DEFAULT_TTL = 300.0
_PREFLIGHT_CACHE_LOCK = threading.Lock()
_PREFLIGHT_CACHE: dict[tuple[str, str, str, str], tuple[float, dict]] = {}
_PREFLIGHT_INFLIGHT: dict[tuple[str, str, str, str], threading.Event] = {}


def _preflight_cache_ttl(cfg=None) -> float:
    """Short per-exit TTL for successful preflight probes (0 disables)."""
    source = cfg if isinstance(cfg, Mapping) else CFG
    _raw_registration: object = source.get("registration")
    registration = _raw_registration if isinstance(_raw_registration, Mapping) else {}
    raw = registration.get("preflight_cache_ttl_seconds")
    if raw is None:
        return _PREFLIGHT_CACHE_DEFAULT_TTL
    try:
        return max(0.0, min(float(raw), 600.0))
    except (TypeError, ValueError):
        return _PREFLIGHT_CACHE_DEFAULT_TTL


def clear_preflight_cache() -> None:
    """Clear all cached preflight verdicts (primarily for tests)."""
    with _PREFLIGHT_CACHE_LOCK:
        _PREFLIGHT_CACHE.clear()
    clear_scheme_cache()


def _gateway_cache_key(proxy: str | None) -> str:
    normalized = normalize_proxy_url(proxy or "")
    return (strip_session_id(normalized) or normalized) if normalized else ""


def _preflight_cache_proxy_key(proxy: str | None) -> str:
    """Return a credential-free preflight cache key for one proxy identity.

    Static gateways can safely share a short-lived verdict.  Sticky providers
    are different: two session ids behind the same host:port can exit through
    different IPs and receive different Cloudflare decisions.  Keep those
    verdicts isolated while hashing the full URL so credentials never reach
    the runtime cache or logs.
    """
    normalized = normalize_proxy_url(proxy or "")
    if not normalized:
        return ""
    gateway = _gateway_cache_key(normalized) or normalized
    if normalized == gateway:
        return gateway
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:24]
    return f"{gateway}#sid-{digest}"


def invalidate_preflight_cache(proxy: str | None = None) -> None:
    """Evict cached preflight entries for ``proxy`` (or all when omitted)."""
    gateway_key = _gateway_cache_key(proxy)
    with _PREFLIGHT_CACHE_LOCK:
        if not gateway_key:
            _PREFLIGHT_CACHE.clear()
        else:
            for key in [
                k
                for k in _PREFLIGHT_CACHE
                if k[0] == gateway_key or k[0].startswith(gateway_key + "#sid-")
            ]:
                _PREFLIGHT_CACHE.pop(key, None)
    invalidate_scheme_cache(proxy)


def touch_preflight_cache(proxy: str | None, *, cfg=None) -> None:
    """Extend cached gateway preflight TTL after a healthy registration."""
    gateway_key = _preflight_cache_proxy_key(proxy)
    ttl = _preflight_cache_ttl(cfg)
    if not gateway_key or ttl <= 0.0:
        return
    expiry = time.monotonic() + ttl
    with _PREFLIGHT_CACHE_LOCK:
        for key, (_old_expiry, verdict) in list(_PREFLIGHT_CACHE.items()):
            if key[0] == gateway_key:
                _PREFLIGHT_CACHE[key] = (expiry, verdict)


def fresh_preflight_verdict(proxy: str | None) -> dict | None:
    """Return an unexpired OpenAI-edge preflight verdict for ``proxy``'s gateway, if present."""
    gateway_key = _preflight_cache_proxy_key(proxy)
    if not gateway_key:
        return None
    now = time.monotonic()
    with _PREFLIGHT_CACHE_LOCK:
        for key, (expiry, verdict) in list(_PREFLIGHT_CACHE.items()):
            if key[0] == gateway_key and expiry > now and verdict.get("ok"):
                return dict(verdict)
    return None


def _preflight_cache_acquire(
    cache_key: tuple[str, str, str, str],
) -> tuple[dict | None, threading.Event | None]:
    """Return a cached verdict or claim the singleflight slot for ``cache_key``."""
    for _round in range(2):
        wait_event: threading.Event | None = None
        own_event: threading.Event | None = None
        now = time.monotonic()
        with _PREFLIGHT_CACHE_LOCK:
            cached = _PREFLIGHT_CACHE.get(cache_key)
            if cached is not None and cached[0] > now:
                return dict(cached[1]), None
            if cached is not None:
                _PREFLIGHT_CACHE.pop(cache_key, None)
            wait_event = _PREFLIGHT_INFLIGHT.get(cache_key)
            if wait_event is None:
                own_event = threading.Event()
                _PREFLIGHT_INFLIGHT[cache_key] = own_event
                return None, own_event
        wait_event.wait(timeout=30.0)
        now = time.monotonic()
        with _PREFLIGHT_CACHE_LOCK:
            cached = _PREFLIGHT_CACHE.get(cache_key)
            if cached is not None and cached[0] > now:
                return dict(cached[1]), None
    return None, None


def _preflight_cache_release(
    cache_key: tuple[str, str, str, str],
    own_event: threading.Event | None,
) -> None:
    """Wake any followers waiting on ``cache_key``."""
    if own_event is None:
        return
    with _PREFLIGHT_CACHE_LOCK:
        if _PREFLIGHT_INFLIGHT.get(cache_key) is own_event:
            _PREFLIGHT_INFLIGHT.pop(cache_key, None)
    own_event.set()


def _proxy_attempts_bounded(value, default=1, ceiling=3):
    """Clamp the probe attempt count without trusting the config type."""
    try:
        attempts = int(value or default)
    except (TypeError, ValueError):
        attempts = default
    return max(1, min(attempts, ceiling))


_ORIG_TRANSPORT_SESSION = _transport_session
_ORIG_REQUEST_WITH_RETRY = request_with_retry
_PREFLIGHT_CHECK_TIMEOUT_SECONDS = 8


def _extract_cf_country(headers: object) -> str:
    if isinstance(headers, Mapping):
        raw = headers.get("cf-ipcountry") or headers.get("CF-IPCountry") or ""
    else:
        getter = getattr(headers, "get", None)
        raw = (getter("cf-ipcountry") or getter("CF-IPCountry") or "") if callable(getter) else ""
    code = str(raw or "").strip().upper()
    return code if len(code) == 2 and code.isalpha() and code not in {"XX", "T1"} else ""


def _preflight_timeout_seconds(cfg=None) -> float:
    """Per-request preflight timeout in seconds (default 8, range 1..120)."""
    source = cfg if isinstance(cfg, Mapping) else CFG
    _raw_registration: object = source.get("registration")
    registration = _raw_registration if isinstance(_raw_registration, Mapping) else {}
    raw = registration.get("preflight_timeout_seconds")
    if raw is None:
        return float(_PREFLIGHT_CHECK_TIMEOUT_SECONDS)
    try:
        return max(1.0, min(120.0, float(raw)))
    except (TypeError, ValueError):
        return float(_PREFLIGHT_CHECK_TIMEOUT_SECONDS)


def _run_single_preflight_check(
    *,
    candidate: str | None,
    profile_name: str,
    impersonate: str,
    label: str,
    url: str,
    allow_http_error: bool,
    headers: dict[str, str],
    timeout: float = _PREFLIGHT_CHECK_TIMEOUT_SECONDS,
) -> tuple[int, str, Any, str]:
    if profile_name:
        set_auth_fingerprint(profile_name)
    session = _transport_session()
    _apply_tls_fingerprint(session, CFG)
    try:
        session.trust_env = False
    except Exception:  # broad-except: compat
        pass
    session.proxies = {"http": candidate, "https": candidate} if candidate else {"http": "", "https": ""}
    try:
        response = request_with_retry(
            session,
            "get",
            url,
            headers=headers,
            timeout=timeout,
            attempts=1,
            impersonate=impersonate,
            label=f"preflight {label}",
        )
        status = int(getattr(response, "status_code", 0) or 0)
        body = str(getattr(response, "text", "") or "") if not allow_http_error and status >= 400 else ""
        resp_headers = getattr(response, "headers", None)
        return status, body, resp_headers, _extract_cf_country(resp_headers)
    finally:
        try:
            session.close()
        except Exception:  # broad-except: compat
            pass


def _run_preflight_attempt(
    checks: tuple[tuple[str, str, str, bool], ...],
    candidate: str | None,
    timeout: float = _PREFLIGHT_CHECK_TIMEOUT_SECONDS,
) -> tuple[dict[str, Any], str]:
    active_profile = current_auth_fingerprint()
    profile_name = str(active_profile.get("name") or active_profile.get("impersonate") or "")
    impersonate = auth_impersonate()
    prepared_checks = [
        (
            label,
            url,
            allow_http_error,
            openai_auth_headers(
                referer=referer,
                origin=url.split("/", 3)[0] + "//" + url.split("/", 3)[2],
                accept="text/html,application/xhtml+xml",
                include_trace=True,
                extra={
                    "Sec-Fetch-Dest": "document",
                    "Sec-Fetch-Mode": "navigate",
                    "Sec-Fetch-Site": "same-site",
                    "Upgrade-Insecure-Requests": "1",
                },
            ),
        )
        for label, url, referer, allow_http_error in checks
    ]
    with ThreadPoolExecutor(max_workers=len(prepared_checks)) as pool:
        check_futures = [
            (
                label,
                allow_http_error,
                pool.submit(
                    _run_single_preflight_check,
                    candidate=candidate,
                    profile_name=profile_name,
                    impersonate=impersonate,
                    label=label,
                    url=url,
                    allow_http_error=allow_http_error,
                    headers=headers,
                    timeout=timeout,
                ),
            )
            for label, url, allow_http_error, headers in prepared_checks
        ]
        outcomes = [(label, allow_http_error, fut.result()) for label, allow_http_error, fut in check_futures]
    measured_country = ""
    for label, allow_http_error, (status, body, resp_headers, cf_country) in outcomes:
        if cf_country and not measured_country:
            measured_country = cf_country
        if not allow_http_error and status >= 400:
            if classify_edge_response(status, body, resp_headers) == BLOCKED:
                logger.warning(
                    "registration preflight %s: exit challenged by Cloudflare (http_%s)",
                    label,
                    status,
                )
                raise RuntimeError(f"registration_preflight_failed:{label}:{CLOUDFLARE_CHALLENGE_MARKER}")
            raise RuntimeError(f"registration_preflight_failed:{label}:http_{status}")
    return active_profile, measured_country


def registration_network_preflight(proxy=None, *, proxy_attempts: int = 2, use_cache: bool | None = None):
    """Validate the auth edge nodes before claiming a mailbox.

    Probes the browser entry page, the Sentinel frame and the ChatGPT backend.
    A Cloudflare refusal on any mandatory check is raised with the
    :data:`CLOUDFLARE_CHALLENGE_MARKER` suffix so the caller can drop the exit
    instead of treating it as a transient failure.
    """
    capabilities = curl_cffi_capabilities()
    profile_capabilities = auth_fingerprint_capabilities()
    if not capabilities["version_ok"] and profile_capabilities["missing"]:
        # Derive the range from the constants the capability check actually
        # uses: the previous hand-written "0.15.x_or_0.16.x" string went stale
        # the moment the bracket moved (2026-11-19).
        raise RuntimeError(
            f"auth_fingerprint_unavailable:curl_cffi_requires_0.{CURL_CFFI_MIN_MINOR}.x_to_0.{CURL_CFFI_MAX_MINOR}.x"
        )
    if profile_capabilities["missing"]:
        raise RuntimeError("auth_fingerprint_unavailable:" + ",".join(profile_capabilities["missing"]))
    chat_base = str((CFG.get("chatgpt") or {}).get("chat_base_url") or endpoints.CHATGPT_BASE).rstrip("/")
    auth_base = str((CFG.get("chatgpt") or {}).get("auth_base_url") or endpoints.AUTH_BASE).rstrip("/")
    sentinel_url = "https://sentinel.openai.com/backend-api/sentinel/frame.html?sv=" + _sentinel_frame_version()
    login_page = _preflight_login_page()
    if login_page == "legacy":
        login_url = f"{auth_base}/log-in"
        login_referer = f"{chat_base}/login"
    else:
        # The entry page a real browser navigates to.  Do not "simplify" this
        # back to ``{auth_base}/log-in``: that endpoint is only ever reached by
        # an in-flow authorize redirect, never by a standalone navigation.
        login_url = f"{chat_base}/auth/login?next=%2F"
        login_referer = f"{chat_base}/"
    checks = (
        ("chatgpt-login", login_url, login_referer, False),
        ("sentinel-frame", sentinel_url, login_url, False),
        # The endpoint requires an AT, so an HTTP 401/403 is expected here.  A
        # transport failure is not: it would discard an already-created account
        # later when the registration AT is validated.
        ("chatgpt-backend", CODEX_USAGE_URL, f"{chat_base}/", True),
    )
    candidate = normalize_proxy_url(proxy or "") or None
    cache_ttl = _preflight_cache_ttl()
    cache_enabled = (
        bool(candidate)
        and cache_ttl > 0.0
        and (
            use_cache is True
            or (
                use_cache is None
                and _transport_session is _ORIG_TRANSPORT_SESSION
                and request_with_retry is _ORIG_REQUEST_WITH_RETRY
            )
        )
    )
    cache_proxy_key = _preflight_cache_proxy_key(candidate) if candidate else ""
    cache_key = (cache_proxy_key, chat_base, auth_base, login_page)
    own_event: threading.Event | None = None
    if cache_enabled:
        cached_verdict, own_event = _preflight_cache_acquire(cache_key)
        if cached_verdict is not None:
            return cached_verdict
    last_error = None
    check_timeout = _preflight_timeout_seconds()
    try:
        for attempt in range(_proxy_attempts_bounded(proxy_attempts)):
            try:
                active_profile, measured_country = _run_preflight_attempt(checks, candidate, timeout=check_timeout)
                result: dict[str, object] = {"ok": True, "profile": active_profile["impersonate"]}
                if measured_country:
                    result["country_code"] = measured_country
                original = normalize_proxy_url(proxy or "") or ""
                if candidate and candidate != original:
                    result["proxy"] = candidate
                if cache_enabled and candidate:
                    store_proxy_key = _preflight_cache_proxy_key(candidate) or candidate
                    store_key = (store_proxy_key, chat_base, auth_base, login_page)
                    # Cache the gateway verdict without another account's rotated proxy URL
                    # so subsequent accounts keep their own sticky session id.
                    stored_verdict: dict[str, object] = {"ok": True, "profile": result["profile"]}
                    if measured_country:
                        stored_verdict["country_code"] = measured_country
                    with _PREFLIGHT_CACHE_LOCK:
                        _PREFLIGHT_CACHE[store_key] = (time.monotonic() + cache_ttl, stored_verdict)
                    if candidate.startswith(("socks5h://", "socks5://")):
                        _remember_proxy_scheme(candidate, candidate.split("://", 1)[0].lower())
                return result
            except Exception as exc:  # broad-except: compat
                last_error = exc
                if candidate:
                    invalidate_preflight_cache(candidate)
                if attempt + 1 >= _proxy_attempts_bounded(proxy_attempts) or not candidate:
                    break
                candidate = refresh_proxy_sid(candidate)
    finally:
        _preflight_cache_release(cache_key, own_event)
    raise RuntimeError(str(last_error or "registration_preflight_failed"))
