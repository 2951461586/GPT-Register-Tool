import contextlib
import json
import logging
import os
import re
import threading
import time
import uuid

from curl_cffi import requests as curl_requests

from ..transport import endpoints
from ..codex.sentinel import import_cookie_header
from ..transport.auth_headers import auth_impersonate, auth_user_agent
from ..config import CFG
from ..kernel.paths import runtime_file
from ..proxy.entry import (
    normalize_proxy_url,
    redact_proxy_text as _phone_redact_proxy_text,
    redact_proxy_url as _phone_redact_proxy_url,
)
from ..observability.operator_output import emit as _emit
from ..sentinel import client as _sentinel_client
from ..kernel.native_loader import load_native_module

_LOGGER = logging.getLogger(__name__)

_NATIVE_SENTINEL_TOKENS = load_native_module(
    "sms-registration-rs", "sms_registration_rs.sentinel_tokens", "RUST_ANYTHING_UNIT_SENTINEL_TOKENS"
)
_NATIVE_SOLVE_POW = getattr(_NATIVE_SENTINEL_TOKENS, "_solve_pow", None)
_NATIVE_SENTINEL_DEVICE_CHECK = load_native_module(
    "sms-registration-rs",
    "sms_registration_rs.sentinel_device_check",
    "RUST_ANYTHING_UNIT_SENTINEL_DEVICE_CHECK",
)
_NATIVE_VALIDATE_SENTINEL_DEVICE_PAYLOAD = getattr(
    _NATIVE_SENTINEL_DEVICE_CHECK, "_validate_sentinel_device_payload", None
)

SENTINEL_CACHE_FILE = runtime_file(CFG, "sentinel_cache.json")

# Guards reads/writes of the shared sentinel cache file. Batch workers can reach
# _save_sentinel_cache concurrently (e.g. a mid-flow oauth-token refresh), so
# serialize file access to avoid interleaved writes and torn reads.
_sentinel_cache_lock = threading.Lock()
_sentinel_metrics_lock = threading.Lock()
_sentinel_metrics = {
    "requests": 0,
    "success": 0,
    "failure": 0,
    "fallbacks": 0,
    "queue_wait_ms": 0.0,
    "duration_ms": 0.0,
    "providers": {},
}
_sentinel_provider_health: dict[str, dict[str, float]] = {}


# Re-export phone_proxy helpers under sentinel_tokens-local names so
# existing call-sites keep working while the bodies live in one place.
_redact_proxy_url = _phone_redact_proxy_url
_redact_proxy_text = _phone_redact_proxy_text


def _as_int(value, default: int = 0) -> int:
    """``int(value)`` that never raises.

    The provider-health / metrics counters are read back from a hand-editable
    cache; a malformed value must degrade to the default, not abort token
    issuance. Mirrors the safe-coercion convention used by ``ProxyStateStore``.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value, default: float = 0.0) -> float:
    """``float(value)`` that never raises."""
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_json_loads(text, default=None):
    """``json.loads`` that never raises (malformed cache/token payload -> ``default``)."""
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _get_cached_sentinel(force_fresh=False):
    if force_fresh:
        return None
    with _sentinel_cache_lock:
        if SENTINEL_CACHE_FILE.exists():
            try:
                with open(SENTINEL_CACHE_FILE) as f:
                    cache = json.load(f)
                age = time.time() - cache.get("ts", 0)
                ttl = int((CFG.get("timeouts") or {}).get("token_cache_ttl", 600) or 600)
                if age < ttl and cache.get("sentinel_token"):
                    _emit(_LOGGER, f"[*] Using cached sentinel token (age: {age:.0f}s)")
                    return cache
            except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
                _emit(_LOGGER, f"  [!] Sentinel cache read failed: {exc}")
    return None


def _save_sentinel_cache(data):
    payload = dict(data or {})
    payload["ts"] = time.time()
    with _sentinel_cache_lock:
        tmp_path = SENTINEL_CACHE_FILE.with_name(f"{SENTINEL_CACHE_FILE.name}.{uuid.uuid4().hex}.tmp")
        try:
            with open(tmp_path, "w") as f:
                json.dump(payload, f, ensure_ascii=False)
            tmp_path.replace(SENTINEL_CACHE_FILE)
        except (OSError, TypeError, ValueError) as exc:
            # A cache write must never abort issuance: the token is already in
            # hand, and the next call simply misses the cache and re-fetches.
            _emit(_LOGGER, "  [!] Sentinel cache write failed: %s", exc)
            return
    _emit(_LOGGER, f"[*] Sentinel token cached")


def cookie_jar_header(cookies):
    if not cookies:
        return ""
    try:
        if hasattr(cookies, "get_dict"):
            items = cookies.get_dict().items()
        else:
            items = []
            for cookie in cookies:
                if hasattr(cookie, "name") and hasattr(cookie, "value"):
                    items.append((cookie.name, cookie.value))
                elif isinstance(cookie, str):
                    try:
                        value = cookies.get(cookie)
                    except Exception:
                        value = ""
                    items.append((cookie, value))
        return "; ".join(f"{name}={value}" for name, value in items if name and value)
    except Exception:
        return ""


def sentinel_device_id(sentinel_data):
    data = sentinel_data or {}
    did = str(data.get("oai_did") or "").strip()
    if did:
        return did
    try:
        token = json.loads(str(data.get("sentinel_token") or "{}"))
        return str(token.get("id") or "").strip()
    except Exception:
        return ""


def _validate_sentinel_device_payload(
    expected: str,
    actual: str,
    sentinel_token: str,
    sentinel_oauth_token: str,
    cookie_header: str,
) -> str:
    """Validate Sentinel token JSON IDs and cookie ``oai-did`` against ``expected``."""
    if _NATIVE_VALIDATE_SENTINEL_DEVICE_PAYLOAD is not None and all(
        isinstance(value, str) for value in (expected, actual, sentinel_token, sentinel_oauth_token, cookie_header)
    ):
        return str(
            _NATIVE_VALIDATE_SENTINEL_DEVICE_PAYLOAD(
                expected, actual, sentinel_token, sentinel_oauth_token, cookie_header
            )
        )
    if expected and actual and expected != actual:
        return "sentinel_extract_failed: oai-did does not match Sentinel device id"
    resolved_actual = expected if (expected and not actual) else actual
    for key, raw in (("sentinel_token", sentinel_token), ("sentinel_oauth_token", sentinel_oauth_token)):
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
            token_id = str(parsed.get("id") or "").strip()
        except (json.JSONDecodeError, ValueError, TypeError, AttributeError):
            return f"sentinel_extract_failed: invalid {key}"
        if expected and token_id != expected:
            return f"sentinel_extract_failed: {key} id does not match oai-did"
    if expected and resolved_actual != expected:
        return "sentinel_extract_failed: missing Sentinel device id"
    if expected and cookie_header:
        cookie_match = re.search(r"(?:^|[;\s])oai-did=([^;\s]+)", cookie_header, re.I)
        if cookie_match and cookie_match.group(1).strip() != expected:
            return "sentinel_extract_failed: cookie oai-did does not match Sentinel device id"
    return ""


def assert_sentinel_device_id(sentinel_data, device_id: str) -> str:
    """Validate every Sentinel token and cookie identity before auth requests."""
    expected = str(device_id or "").strip()
    _raw_data: object = sentinel_data
    data: dict = _raw_data if isinstance(_raw_data, dict) else {}
    actual = str(data.get("oai_did") or "").strip()
    sentinel_token = str(data.get("sentinel_token") or "").strip()
    sentinel_oauth_token = str(data.get("sentinel_oauth_token") or "").strip()
    cookie_header = str(data.get("cookie_str") or data.get("cookie_header") or "")
    error = _validate_sentinel_device_payload(
        expected,
        actual,
        sentinel_token,
        sentinel_oauth_token,
        cookie_header,
    )
    if error:
        raise ValueError(error)
    if expected and not actual:
        actual = expected
    for header_key in ("headers", "auth_headers"):
        headers = data.get(header_key)
        if isinstance(headers, dict):
            header_did = next(
                (
                    str(value).strip()
                    for key, value in headers.items()
                    if str(key).lower() in {"oai-did", "oai-device-id"} and value
                ),
                "",
            )
            if expected and header_did and header_did != expected:
                raise ValueError("sentinel_extract_failed: auth header oai-did does not match Sentinel device id")
    return expected or actual


def set_oai_did_cookie(session, did):
    if did:
        for domain in (".openai.com", "chatgpt.com"):
            try:
                session.cookies.set("oai-did", did, domain=domain, path="/")
            except Exception:
                continue


def import_sentinel_cookies(session, sentinel_data, did):
    cookie_str = str((sentinel_data or {}).get("cookie_str") or "").strip()
    if cookie_str:
        import_cookie_header(session, cookie_str, "auth.openai.com")
    set_oai_did_cookie(session, did)


def _solve_pow(seed, difficulty_hex):
    """Solve sentinel proof-of-work (SHA3-512). Mirrors standalone-phone-protocol."""
    if _NATIVE_SOLVE_POW is not None and isinstance(seed, str) and isinstance(difficulty_hex, str):
        return _NATIVE_SOLVE_POW(seed, difficulty_hex)
    import base64
    import hashlib
    import struct

    try:
        difficulty_int = int(difficulty_hex, 16)
    except (ValueError, TypeError):
        return ""
    prefix_len = (len(difficulty_hex) + 1) // 2
    for n in range(500000):
        digest = hashlib.sha3_512(f"{seed}{n}".encode()).digest()
        value = 0
        for i in range(prefix_len):
            value = (value << 8) + digest[i]
        if value <= difficulty_int:
            return base64.b64encode(struct.pack(">Q", n)).decode()
    return ""


def sentinel_frame_version():
    from ..sentinel.bundle import sentinel_version

    return sentinel_version()


def _build_sentinel_pow_token(flow_data, did, flow):
    if not flow_data or not flow_data.get("token"):
        return ""
    pow_info = flow_data.get("proofofwork", {}) if isinstance(flow_data, dict) else {}
    t = ""
    if pow_info.get("required") and pow_info.get("seed") and pow_info.get("difficulty"):
        _emit(_LOGGER, f"  [*] Solving sentinel PoW flow={flow} difficulty={pow_info['difficulty']}...")
        t = _solve_pow(str(pow_info["seed"]), str(pow_info["difficulty"]))
        if not t:
            _emit(_LOGGER, f"  [!] PoW solve failed for flow={flow}, proceeding without it")
    return json.dumps(
        {
            "p": flow_data.get("p", ""),
            "t": t,
            "c": flow_data.get("token", ""),
            "id": did,
            "flow": flow,
        }
    )


def extract_sentinel_http(proxy=None, persist=True, device_id=None):
    """Extract sentinel tokens via direct HTTP POST (no browser needed).

    Mirrors fetchSentinelViaProtocol from standalone-phone-protocol.
    Uses curl_cffi which handles socks5h:// properly with remote DNS.

    ``persist`` controls whether the freshly-extracted token is written to the
    shared cache. Mid-flow per-account refreshes must pass ``persist=False`` so a
    token carrying a new device_id does not clobber the cache another concurrent
    worker is relying on.
    """
    did = str(device_id or uuid.uuid4())
    session = curl_requests.Session()
    try:
        return _extract_sentinel_http_body(session, proxy=proxy, did=did, persist=persist)
    finally:
        with contextlib.suppress(Exception):
            close = getattr(session, "close", None)
            if callable(close):
                close()


def _extract_sentinel_http_body(session, *, proxy, did: str, persist: bool):
    email_flow_name = _sentinel_client.EMAIL_OTP_VALIDATE_FLOW
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}

    flows = ["username_password_create", "authorize_continue", "oauth_create_account"]
    results = {}

    def _request_flow(flow: str) -> dict | None:
        """POST one flow; ``None`` on any failure, with the reason printed once.

        Returning ``None`` instead of raising keeps the callers free of their own
        broad handlers: the loop below decides that *these* failures are fatal
        and the optional fourth flow decides they are not, without a second
        ``except Exception`` block (the broad-except ratchet counts blocks, not
        decisions).
        """
        try:
            resp = session.post(
                "https://sentinel.openai.com/backend-api/sentinel/req",
                data=json.dumps({"p": "", "id": did, "flow": flow}),
                headers={
                    "Content-Type": "text/plain;charset=UTF-8",
                    "Accept": "*/*",
                    "Origin": "https://sentinel.openai.com",
                    "Referer": f"https://sentinel.openai.com/backend-api/sentinel/frame.html?sv={sentinel_frame_version()}",
                    "User-Agent": auth_user_agent(),
                },
                timeout=30,
                impersonate=auth_impersonate(),
            )
            return resp.json()
        except Exception as e:
            _emit(_LOGGER, f"  [!] HTTP sentinel fetch failed for flow={flow}: {_redact_proxy_text(e, proxy)}")
            return None

    for flow in flows:
        data = _request_flow(flow)
        if data is None:
            return None
        results[flow] = data

    # Best-effort 4th flow (``email_otp_validate``, see
    # ``sentinel.client.EMAIL_OTP_VALIDATE_FLOW``). Deliberately **non-fatal**:
    # this is already the last-resort issuer, and the three flows above are what
    # the registration lane needs to reach ``create_account``. Letting an
    # unavailable newer flow fail the whole call would turn an optional A/B arm
    # into a batch-wide failure of the fallback path.
    email_flow = _request_flow(email_flow_name)
    if email_flow:
        results[email_flow_name] = email_flow

    upc = results.get("username_password_create", {})
    authorize = results.get("authorize_continue", {})
    oauth = results.get("oauth_create_account", {})

    if not upc.get("token"):
        _emit(_LOGGER, "  [!] HTTP sentinel: no token in username_password_create response")
        return None
    if not authorize.get("token") or not authorize.get("so"):
        _emit(_LOGGER, "  [!] HTTP sentinel: no token in authorize_continue response")
        return None

    # Build sentinel_token (same structure as browser path)
    sentinel_token = _build_sentinel_pow_token(upc, did, "username_password_create")
    sentinel_authorize_token = _build_sentinel_pow_token(authorize, did, "authorize_continue")
    sentinel_oauth_token = _build_sentinel_pow_token(oauth, did, "oauth_create_account")

    # Build sentinel_so_token
    sentinel_so_obj = {
        "so": oauth.get("so", oauth.get("token", "")),
        "c": oauth.get("token", ""),
        "id": did,
        "flow": "oauth_create_account",
    }
    authorize_so_obj = {
        "so": authorize.get("so", authorize.get("token", "")),
        "c": authorize.get("token", ""),
        "id": did,
        "flow": "authorize_continue",
    }
    sentinel_so_token = json.dumps(sentinel_so_obj)

    # Get auth cookies via HTTP (prime the session)
    try:
        auth_base = CFG["chatgpt"].get("auth_base_url", endpoints.AUTH_BASE)
        session.cookies.set("oai-did", did, domain=".openai.com", path="/")
        prime_resp = session.get(
            f"{auth_base}/create-account",
            headers={
                "User-Agent": auth_user_agent(),
                "Accept": "text/html,application/xhtml+xml",
            },
            timeout=30,
            impersonate=auth_impersonate(),
        )
        # Extract cookies from the session
        cookie_str = cookie_jar_header(session.cookies)
        # Ensure oai-did cookie is set
        session.cookies.set("oai-did", did, domain=".openai.com")
        cookie_str = "; ".join(item for item in (f"oai-did={did}", cookie_str) if item)
    except Exception as e:
        _emit(_LOGGER, f"  [!] Auth prime request failed: {_redact_proxy_text(e, proxy)}")
        cookie_str = f"oai-did={did}"

    result = {
        "sentinel_token": sentinel_token,
        "sentinel_authorize_continue_token": sentinel_authorize_token,
        "sentinel_oauth_token": sentinel_oauth_token,
        "sentinel_so_token": sentinel_so_token,
        "sentinel_authorize_continue_so_token": json.dumps(authorize_so_obj),
        "cookie_str": cookie_str,
        "oai_did": did,
    }
    email_flow_data = results.get(email_flow_name) or {}
    if email_flow_data.get("token"):
        result["sentinel_email_otp_validate_token"] = _build_sentinel_pow_token(email_flow_data, did, email_flow_name)
        result["sentinel_email_otp_validate_so_token"] = json.dumps(
            {
                "so": email_flow_data.get("so", email_flow_data.get("token", "")),
                "c": email_flow_data.get("token", ""),
                "id": did,
                "flow": email_flow_name,
            }
        )
    assert_sentinel_device_id(result, did)
    if persist:
        _save_sentinel_cache(result)
    return result


def _sentinel_mode():
    _raw_cfg: object = CFG.get("email_registration")
    cfg: dict = _raw_cfg if isinstance(_raw_cfg, dict) else {}
    raw = (
        str(cfg.get("sentinel_mode") or cfg.get("sentinel_provider") or CFG.get("sentinel_mode") or "auto")
        .strip()
        .lower()
    )
    if raw in {"quickjs", "js", "sdk"}:
        return "quickjs"
    if raw in {"http", "pow", "python", "legacy"}:
        return "http"
    if raw in {"browser", "playwright"}:
        return "browser"
    return "auto"


def _quickjs_enabled():
    if os.environ.get("OPENAI_SENTINEL_DISABLE_QUICKJS"):
        return False
    return _sentinel_mode() in {"auto", "quickjs"}


def _http_fallback_enabled() -> bool:
    _raw_cfg: object = CFG.get("email_registration")
    cfg: dict = _raw_cfg if isinstance(_raw_cfg, dict) else {}
    value = cfg.get("sentinel_allow_http_fallback")
    # Strict boolean: a truthy string must not enable the fallback.
    return isinstance(value, bool) and value


def sentinel_max_concurrency():
    _raw_cfg: object = CFG.get("email_registration")
    cfg: dict = _raw_cfg if isinstance(_raw_cfg, dict) else {}
    try:
        value = int(cfg.get("sentinel_max_concurrency", 2) or 2)
    except (TypeError, ValueError):
        value = 2
    return max(1, min(value, 4))


def _sentinel_circuit_config() -> tuple[int, int]:
    _raw_cfg: object = CFG.get("email_registration")
    cfg: dict = _raw_cfg if isinstance(_raw_cfg, dict) else {}
    try:
        failures = max(1, min(int(cfg.get("sentinel_circuit_failures") or 3), 20))
    except (TypeError, ValueError):
        failures = 3
    try:
        cooldown = max(5, min(int(cfg.get("sentinel_circuit_cooldown_seconds") or 60), 900))
    except (TypeError, ValueError):
        cooldown = 60
    return failures, cooldown


def _provider_available(provider: str, *, explicit: bool = False) -> bool:
    if explicit:
        return True
    with _sentinel_metrics_lock:
        state = _sentinel_provider_health.get(provider) or {}
        return _as_float(state.get("cooldown_until")) <= time.time()


def _record_provider(provider: str, ok: bool, duration_ms: float) -> None:
    failure_limit, cooldown = _sentinel_circuit_config()
    with _sentinel_metrics_lock:
        providers = _sentinel_metrics.setdefault("providers", {})
        metrics = providers.setdefault(provider, {"attempts": 0, "success": 0, "failure": 0, "duration_ms": 0.0})
        metrics["attempts"] += 1
        metrics["success" if ok else "failure"] += 1
        metrics["duration_ms"] += round(duration_ms, 3)
        health = _sentinel_provider_health.setdefault(provider, {"consecutive_failures": 0.0, "cooldown_until": 0.0})
        if ok:
            health["consecutive_failures"] = 0.0
            health["cooldown_until"] = 0.0
        else:
            health["consecutive_failures"] = _as_float(health.get("consecutive_failures")) + 1.0
            if health["consecutive_failures"] >= failure_limit:
                health["cooldown_until"] = time.time() + cooldown


def sentinel_metrics_snapshot(reset: bool = False) -> dict:
    """Return aggregate, token-free extraction performance metrics."""
    with _sentinel_metrics_lock:
        snapshot = _safe_json_loads(json.dumps(_sentinel_metrics), {})
        snapshot["circuits"] = {
            provider: {
                "consecutive_failures": _as_int(state.get("consecutive_failures")),
                "cooldown_remaining_seconds": max(0, _as_int(_as_float(state.get("cooldown_until")) - time.time())),
            }
            for provider, state in _sentinel_provider_health.items()
        }
        if reset:
            _sentinel_metrics.update(
                {
                    "requests": 0,
                    "success": 0,
                    "failure": 0,
                    "fallbacks": 0,
                    "queue_wait_ms": 0.0,
                    "duration_ms": 0.0,
                    "providers": {},
                }
            )
        return snapshot


def _extract_sentinel_quickjs(proxy=None, persist=True, device_id=None):
    """Compatibility facade for the vendored Node SDK runner."""
    if not _quickjs_enabled():
        return None
    did = str(device_id or uuid.uuid4())
    try:
        # Import the submodule directly rather than the `sms_tool.sentinel`
        # package entry point. That entry re-exports from `client`, which
        # imports back into this module for `_extract_sentinel` - going through
        # it made the two modules mutually dependent through the package init.
        from ..sentinel.client import issue_sentinel_bundle

        result = issue_sentinel_bundle(
            device_id=did,
            proxy=proxy,
        )
    except Exception as exc:
        _emit(_LOGGER, f"  [!] Sentinel Node runner unavailable: {_redact_proxy_text(exc, proxy)}")
        return None
    try:
        assert_sentinel_device_id(result, did)
    except ValueError as exc:
        _emit(_LOGGER, f"  [!] Sentinel Node runner identity mismatch: {exc}")
        return None
    if persist:
        _save_sentinel_cache(result)
    return result


# Fresh account registrations may extract Sentinel data concurrently, but the
# gate remains deliberately small to avoid overwhelming sentinel.openai.com.
_sentinel_extraction_gate = threading.BoundedSemaphore(sentinel_max_concurrency())
_sentinel_cache_fill_lock = threading.Lock()


def _extract_sentinel_uncached(proxy=None, persist=True, browser_headless: bool | None = None, device_id=None):
    mode = _sentinel_mode()
    if mode == "http" and not _http_fallback_enabled():
        _emit(_LOGGER, "[!] Sentinel HTTP PoW mode is disabled; real SDK extraction is required")
        return None
    providers = [mode] if mode != "auto" else ["quickjs"]
    attempted = 0
    for provider in providers:
        if not _provider_available(provider, explicit=mode != "auto"):
            continue
        if attempted:
            with _sentinel_metrics_lock:
                _sentinel_metrics["fallbacks"] += 1
        attempted += 1
        started = time.perf_counter()
        if provider == "quickjs":
            _emit(_LOGGER, "[*] Extracting sentinel tokens via QuickJS SDK...")
            result = _extract_sentinel_quickjs(proxy, persist=persist, device_id=device_id)
        elif provider == "http":
            _emit(_LOGGER, "[*] Extracting sentinel tokens via HTTP protocol...")
            if device_id:
                result = extract_sentinel_http(proxy, persist=persist, device_id=device_id)
            else:
                result = extract_sentinel_http(proxy, persist=persist)
        else:
            _emit(_LOGGER, "[*] Falling back to browser Sentinel extraction...")
            browser_proxy = (
                proxy.replace("socks5h://", "socks5://") if proxy and proxy.startswith("socks5h://") else proxy
            )
            result = _extract_sentinel_cloakbrowser(
                browser_proxy,
                persist=persist,
                headless=True if browser_headless is None else bool(browser_headless),
                device_id=device_id,
            )
        duration_ms = (time.perf_counter() - started) * 1000
        _record_provider(provider, bool(result), duration_ms)
        if result:
            result.setdefault("sentinel_source", provider)
            return result
    if mode != "auto":
        _emit(_LOGGER, f"[!] Sentinel {mode} mode failed and fallback is disabled")
    return None


def extract_sentinel(proxy=None, force_fresh=False, persist=True, browser_headless: bool | None = None, device_id=None):
    proxy = normalize_proxy_url(proxy or "") or None
    cached = _get_cached_sentinel(force_fresh=force_fresh)
    if cached:
        return cached

    if force_fresh:
        queued = time.perf_counter()
        _sentinel_extraction_gate.acquire()
        queue_ms = (time.perf_counter() - queued) * 1000
        started = time.perf_counter()
        try:
            if browser_headless is None:
                result = _extract_sentinel_uncached(proxy, persist=persist, device_id=device_id)
            else:
                result = _extract_sentinel_uncached(
                    proxy, persist=persist, browser_headless=browser_headless, device_id=device_id
                )
        finally:
            _sentinel_extraction_gate.release()
        duration_ms = (time.perf_counter() - started) * 1000
        with _sentinel_metrics_lock:
            _sentinel_metrics["requests"] += 1
            _sentinel_metrics["success" if result else "failure"] += 1
            _sentinel_metrics["queue_wait_ms"] += round(queue_ms, 3)
            _sentinel_metrics["duration_ms"] += round(duration_ms, 3)
        return result

    # Preserve single-flight cache population for callers that allow reuse.
    with _sentinel_cache_fill_lock:
        cached = _get_cached_sentinel(force_fresh=force_fresh)
        if cached:
            return cached
        with _sentinel_extraction_gate:
            return _extract_sentinel_uncached(proxy, persist=persist, device_id=device_id)


def _extract_sentinel_cloakbrowser(browser_proxy, persist=True, headless=True, device_id=None):
    """Extract sentinel tokens using CloakBrowser."""
    try:
        from cloakbrowser import launch
    except ImportError:
        _emit(_LOGGER, "[Error] pip install cloakbrowser")
        return None

    browser = launch(headless=bool(headless), humanize=True, proxy=browser_proxy)
    ctx = browser.new_context(
        user_agent=auth_user_agent(),
        viewport={"width": 1280, "height": 800},
        locale="en-US",
        timezone_id="America/New_York",
    )
    page = ctx.new_page()

    # Use create-account page (lighter, fewer redirects)
    auth_base = CFG["chatgpt"].get("auth_base_url", endpoints.AUTH_BASE)
    page_url = f"{auth_base}/create-account"

    try:
        page.goto(page_url, wait_until="domcontentloaded", timeout=120000)
    except Exception as e:
        err_msg = str(e)
        if any(marker in err_msg for marker in ("ERR_PROXY", "ERR_TUNNEL", "ERR_CONNECTION")):
            _emit(_LOGGER, f"  [Error] Proxy connection failed: {_redact_proxy_url(browser_proxy)}")
            _emit(_LOGGER, f"  [Error] Please check if your proxy (Clash/V2Ray etc.) is running on the correct port.")
            browser.close()
            return None
        try:
            page.goto(page_url, wait_until="commit", timeout=120000)
        except Exception as e2:
            _emit(_LOGGER, f"  [Error] Page navigation failed: {_redact_proxy_text(e2, browser_proxy)}")
            browser.close()
            return None

    if "error" in page.url:
        _emit(_LOGGER, f"  [Error] Auth page returned error: {page.url[:200]}")
        browser.close()
        return None

    # Wait for Cloudflare challenge to resolve (title changes from "Just a moment..." or empty)
    cf_deadline = time.time() + 180
    cf_waited = 0
    while time.time() < cf_deadline:
        try:
            title = page.title()
        except Exception:
            time.sleep(1)
            continue
        if title and "just a moment" not in title.lower():
            if cf_waited > 5:
                _emit(_LOGGER, f"  Cloudflare challenge resolved after {cf_waited}s")
            break
        if cf_waited > 0 and cf_waited % 30 == 0:
            _emit(_LOGGER, f"  Waiting for Cloudflare challenge... ({cf_waited}s)")
        cf_waited += 1
        time.sleep(1)
    else:
        _emit(_LOGGER, "  [Error] Cloudflare challenge did not resolve in 180s")
        browser.close()
        return None

    # Now wait for SentinelSDK to load (CF challenge can take 10s to 2+ minutes)
    # Use page.evaluate() instead of wait_for_function to avoid CSP unsafe-eval violations
    sdk_deadline = time.time() + 180
    sdk_loaded = False
    while time.time() < sdk_deadline:
        try:
            if page.evaluate("() => typeof window.SentinelSDK !== 'undefined'"):
                sdk_loaded = True
                break
        except Exception:
            pass
        time.sleep(1)
    if not sdk_loaded:
        _emit(_LOGGER, "  SentinelSDK not loaded after 180s! Check proxy connectivity to auth.openai.com")
        browser.close()
        return None
    _emit(_LOGGER, "  SentinelSDK loaded")

    if device_id:
        try:
            page.evaluate(
                "(did) => document.cookie = `oai-did=${encodeURIComponent(did)}; path=/; domain=.openai.com`",
                str(device_id),
            )
        except Exception as exc:
            _emit(_LOGGER, f"  [!] Failed to apply persisted device id: {_redact_proxy_text(exc, browser_proxy)}")
            browser.close()
            return None
    result = _collect_sentinel_tokens(page, ctx, persist=persist)
    if device_id and result:
        try:
            assert_sentinel_device_id(result, str(device_id))
        except ValueError:
            browser.close()
            return None
    browser.close()
    return result


def _collect_sentinel_tokens(page, ctx, persist=True):
    """Call SentinelSDK.init() and extract tokens from the loaded page."""
    page.evaluate("() => SentinelSDK.init()")
    time.sleep(0.5)
    did = page.evaluate("() => document.cookie.match(/oai-did=([^;]+)/)?.[1] || ''")

    def browser_token(flow):
        return page.evaluate(
            """async ({did, flow}) => {
            const raw = await SentinelSDK.token(flow);
            const parsed = JSON.parse(raw);
            parsed.id = did;
            parsed.flow = flow;
            return JSON.stringify(parsed);
        }""",
            {"did": did, "flow": flow},
        )

    sentinel_token = browser_token("username_password_create")
    authorize_token = browser_token("authorize_continue")
    oauth_token = browser_token("oauth_create_account")
    if not authorize_token:
        return None
    authorize_payload = _safe_json_loads(authorize_token, {})
    authorize_so = json.dumps(
        {
            "so": authorize_payload.get("so") or authorize_payload.get("c") or "",
            "c": authorize_payload.get("c") or "",
            "id": did,
            "flow": "authorize_continue",
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )
    oauth_payload = _safe_json_loads(oauth_token, {})
    sentinel_so = json.dumps(
        {
            "so": oauth_payload.get("so") or oauth_payload.get("c") or "",
            "c": oauth_payload.get("c") or "",
            "id": did,
            "flow": "oauth_create_account",
        },
        separators=(",", ":"),
        ensure_ascii=False,
    )

    cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in ctx.cookies())

    result = {
        "sentinel_token": sentinel_token,
        "sentinel_authorize_continue_token": authorize_token,
        "sentinel_authorize_continue_so_token": authorize_so,
        "sentinel_oauth_token": oauth_token,
        "sentinel_so_token": sentinel_so,
        "cookie_str": cookie_str,
        "oai_did": did,
    }
    assert_sentinel_device_id(result, did)
    if persist:
        _save_sentinel_cache(result)
    return result


# Backwards-compatible internal aliases for tests that inspect legacy names.
_cookie_jar_header = cookie_jar_header
_sentinel_device_id = sentinel_device_id
_set_oai_did_cookie = set_oai_did_cookie
_import_sentinel_cookies = import_sentinel_cookies
_sentinel_frame_version = sentinel_frame_version
_extract_sentinel_http = extract_sentinel_http
_sentinel_max_concurrency = sentinel_max_concurrency
_extract_sentinel = extract_sentinel

# Wire one-way legacy fallback hook into sentinel.client without creating a
# reverse import edge from Layer 4 (`sentinel`) to Layer 5 (`registration`).
_sentinel_client.register_legacy_extractor(lambda **kwargs: extract_sentinel(**kwargs))
