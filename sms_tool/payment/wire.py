#!/usr/bin/env python3
r"""中性支付内核 —— Checkout 原语、会话工厂与共享失败词汇。

自 ``paypal/extract.py`` 逐字搬迁（零行为变化）。本模块拥有**跨泳道共享**的
那部分支付能力，因此刻意不以 PayPal 命名：

* ``_new_session`` -- 非 Checkout 阶段（Stripe / approve / ...）的 requests 会话
* ``_checkout_*`` -- Checkout 原语：请求头、device id、Sentinel 顾问头、
  ``_checkout_post`` / ``_checkout_get``
* ``CURRENCY_MAP`` -- 国家 -> 货币映射（checkout billing 用）
* ``_PROVIDER_STAGES`` -- 供应商阶段顺序
* 五个失败词汇类 -- ``CheckoutNotZeroDueError`` / ``PayPalHttpError`` /
  ``CheckoutApprovalBlockedError`` / ``PayPalCapabilityError`` /
  ``PaymentOutcomeUnknownError``
* ``_compact_diagnostic`` -- 诊断文本压缩助手

消费者（UPI 泳道、账号支付资格、capability probe、PayPal 链接）一律从本模块
导入，不再经过以 PayPal 命名的模块。``paypal_extract`` 仍是 PayPal 提链器
``PPLinkExtractor`` 的归属模块，并再导出本模块的符号以保持历史导入与
``patch(...)`` 目标可用。

依赖方向: ``paypal_extract`` -> 本模块。本模块**不得** import
``paypal_extract`` / ``pp_link_helpers`` / ``checkout_contract`` /
``paypal_proxy`` —— 那会把 PayPal 专属依赖拉回中性内核。``CHATGPT_TIMEOUT``
取自 ``timeouts``（常量唯一来源），而不是从 ``pp_link_helpers`` 转一手。
"""

from __future__ import annotations

import logging

from ..transport import endpoints

_LOGGER = logging.getLogger(__name__)

import hashlib
import json
import os
import re
import threading
import time
from typing import Any
from urllib.parse import urlsplit

import requests

from ..transport.auth_headers import (
    AUTH_FINGERPRINT_PROFILES,
    _LEGACY_DEFAULT_ROTATION_EXCLUDED,
    bound_auth_fingerprint_name,
    bound_device_seed,
)

from ..kernel.native_loader import NATIVE_SCALAR_TYPES as _NATIVE_SCALAR_TYPES, load_native_module
from ..kernel.payment_contract import MARKET_CURRENCY_MAP
from ..kernel.timeouts import CHATGPT_TIMEOUT

# curl_cffi functional API (preferred for checkout to avoid Session cookie conflicts)
try:
    from curl_cffi import requests as curl_requests
    from curl_cffi.requests.impersonate import BrowserType as _CurlBrowserType
except ImportError:
    curl_requests = None
    _CurlBrowserType = None

_NATIVE_PAYMENT_WIRE = load_native_module(
    "sms-payment-rs", "sms_payment_rs.payment_wire", "RUST_ANYTHING_UNIT_PAYMENT_WIRE"
)
_NATIVE_EXTRACT_WEB_DEPLOYMENT_ATTESTATION = getattr(_NATIVE_PAYMENT_WIRE, "extract_web_deployment_attestation", None)
_NATIVE_COMPACT_DIAGNOSTIC = getattr(_NATIVE_PAYMENT_WIRE, "_compact_diagnostic", None)


# The cross-lane kernel's surface, and it is exactly the ownership list
# ``docs/architecture.md`` Boundary Rule 20 gives this module -- nothing more.
#
# Deliberately **not** here: ``json`` / ``re`` / ``urlsplit`` / ``requests`` /
# ``curl_requests`` / ``AUTH_FINGERPRINT_PROFILES`` / ``CHATGPT_TIMEOUT``.  Those
# are this module's own imports, not symbols it owns; declaring them would repeat
# the mechanical-split leak that put ``json`` and ``re`` into
# ``paypal_link.__all__`` (see ``tests/governance/test_all_export_hygiene.py``).  They stay
# reachable as attributes, which is all a ``patch.object(payment_wire, ...)``
# target needs.
#
# The leading underscores are part of the contract, not an oversight: the
# Checkout primitives are named that way in Rule 20 and are called across lanes
# (``paypal_extract``, ``upi_link``, ``payment_capability``), so they are the
# interface.
__all__ = [
    "CURRENCY_MAP",
    "CheckoutApprovalBlockedError",
    "CheckoutNotZeroDueError",
    "PayPalCapabilityError",
    "PayPalHttpError",
    "PaymentOutcomeUnknownError",
    "_PROVIDER_STAGES",
    "_checkout_attestation_headers",
    "_checkout_device_id",
    "_checkout_get",
    "_checkout_headers",
    "_checkout_post",
    "_checkout_sentinel_headers",
    "_compact_diagnostic",
    "_is_checkout_create_url",
    "_new_session",
    "env_web_deployment_attestation",
    "extract_web_deployment_attestation",
    "fetch_web_deployment_attestation",
]


# ─── 共享内核（自 paypal_extract 逐字搬迁）────────────────────────────────────


class CheckoutNotZeroDueError(Exception):
    error_code = "checkout_not_zero_due"
    error_stage = "eligibility"
    status = "failed"
    retryable = False

    def __init__(self, amount: int | None, currency: str = ""):
        self.amount = amount
        self.currency = str(currency or "").upper()
        amount_label = "unknown" if amount is None else str(amount)
        super().__init__(f"checkout_not_zero_due: amount={amount_label} {self.currency}".rstrip())


class PayPalHttpError(Exception):
    """Structured, redacted HTTP failure for the PayPal checkout workflow."""

    def __init__(self, stage: str, endpoint: str, response: Any, *, retryable: bool = False):
        self.error_stage = str(stage or "adapter")
        self.http_status = int(getattr(response, "status_code", 0) or 0)
        parts = urlsplit(str(endpoint or ""))
        self.endpoint = f"{parts.scheme}://{parts.netloc}{parts.path}" if parts.netloc else parts.path
        self.provider_error_code = ""
        payload: Any = None
        try:
            payload = response.json()
        except Exception:
            payload = None
        if isinstance(payload, dict):
            for key in ("code", "error_code", "type", "error", "detail"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    self.provider_error_code = value.strip()[:120]
                    break
                if isinstance(value, dict):
                    nested = value.get("code") or value.get("type") or value.get("message")
                    if nested:
                        self.provider_error_code = str(nested).strip()[:120]
                        break
        raw = payload if payload is not None else str(getattr(response, "text", "") or "")
        self.response_summary = _compact_diagnostic(
            json.dumps(raw, ensure_ascii=False) if not isinstance(raw, str) else raw
        )
        self.retryable = bool(retryable)
        super().__init__(self._message())

    def _message(self) -> str:
        code = f" code={self.provider_error_code}" if self.provider_error_code else ""
        return f"{self.error_stage} HTTP {self.http_status}{code}: {self.response_summary}".rstrip()

    def diagnostic(self) -> dict[str, Any]:
        return {
            "http_status": self.http_status,
            "endpoint": self.endpoint,
            "provider_error_code": self.provider_error_code,
            "response_summary": self.response_summary,
        }


class CheckoutApprovalBlockedError(PayPalHttpError):
    """Approval was explicitly blocked; rebuild the Checkout from scratch."""

    rebuild_required = True

    def __init__(self, endpoint: str, response: Any):
        super().__init__("approve", endpoint, response, retryable=True)
        self.error_code = "approve_blocked"
        self.status = "failed"


class PayPalCapabilityError(Exception):
    error_stage = "eligibility"
    status = "failed"
    retryable = False

    def __init__(self, message: str = "paypal_payment_method_unavailable"):
        self.error_code = "paypal_payment_method_unavailable"
        super().__init__(message)


class PaymentOutcomeUnknownError(Exception):
    """A side-effect request was issued but its outcome could not be established.

    ``confirm`` / ``approve`` / ``poll`` are side-effect stages (see
    ``_SIDE_EFFECT_STAGES``): once the request leaves the process, a local
    failure cannot prove the server rejected it.  Re-driving the stage would
    risk a duplicate authorization, so the run terminates as ``unknown`` and the
    caller reconciles instead of retrying.  The attribute names match what
    ``payment_link_manager._classify_exception`` reads.
    """

    status = "unknown"
    retryable = False
    outcome_unknown = True

    def __init__(
        self,
        message: str,
        *,
        stage: str = "approve",
        error_code: str = "payment_outcome_unknown",
    ):
        self.error_stage = stage
        self.stage = stage
        self.error_code = error_code
        super().__init__(message)


# Provider-stage order; every entry owns a ``<stage>_proxy`` attribute.
_PROVIDER_STAGES = ("provider", "stripe_init", "payment_method", "confirm")

#: Canonical country -> currency map derived from ``kernel.payment_contract.MARKET_CURRENCY_MAP``
#: (single source covering all 25 ``BILLING_REGIONS`` plus the 5 extra Stripe markets).
CURRENCY_MAP: dict[str, str] = dict(MARKET_CURRENCY_MAP)

# ─── Session 工厂 ─────────────────────────────────────────────────────────────

_PREFERRED_CHECKOUT_PROFILES = (
    "chrome152",
    "chrome151",
    "chrome146",
    "firefox155",
    "firefox153",
    "firefox147",
)


def _supported_curl_profiles() -> set[str] | None:
    if _CurlBrowserType is not None:
        return {browser.value for browser in _CurlBrowserType}
    return None


def _select_checkout_fingerprint() -> dict[str, str]:
    """Choose the newest active desktop profile supported by the installed ``curl_cffi``."""
    supported = _supported_curl_profiles()
    for name in _PREFERRED_CHECKOUT_PROFILES:
        profile = AUTH_FINGERPRINT_PROFILES.get(name)
        if not profile:
            continue
        if supported is None or profile.get("impersonate") in supported:
            return dict(profile)
    return dict(AUTH_FINGERPRINT_PROFILES["chrome146"])


_CHECKOUT_FINGERPRINT = _select_checkout_fingerprint()


def _resolve_checkout_fingerprint(
    *,
    profile_name: str = "",
    device_id: str = "",
    cookie_header: str = "",
    extra_headers: Any = None,
) -> tuple[dict[str, str], str]:
    """Resolve per-account checkout browser profile and device seed.

    Priority:
    1. Explicit ``profile_name`` passed by caller (saved ``auth_fingerprint_profile``).
    2. Current worker thread's bound registration profile (``bind_account_identity``).
    3. Deterministic mapping from ``device_id`` / ``oai-did`` across active modern profiles.
    4. Module fallback ``_CHECKOUT_FINGERPRINT`` when completely anonymous.
    """
    seed = str(device_id or _checkout_device_id(cookie_header, extra_headers) or bound_device_seed() or "").strip()
    supported = _supported_curl_profiles()

    def _usable(candidate: str) -> dict[str, str] | None:
        key = str(candidate or "").strip().lower()
        while key:
            profile = AUTH_FINGERPRINT_PROFILES.get(key)
            if profile and (supported is None or profile.get("impersonate") in supported):
                return dict(profile)
            if "_" not in key:
                break
            key = key.rsplit("_", 1)[0]
        return None

    for candidate in (profile_name, bound_auth_fingerprint_name()):
        resolved = _usable(candidate)
        if resolved is not None:
            return resolved, seed

    if seed:
        modern = [
            name
            for name, prof in AUTH_FINGERPRINT_PROFILES.items()
            if name not in _LEGACY_DEFAULT_ROTATION_EXCLUDED
            and (supported is None or prof.get("impersonate") in supported)
        ]
        if modern:
            digest = hashlib.sha256(f"checkout-fp/v1/{seed}".encode("utf-8")).digest()
            choice = modern[int.from_bytes(digest[:8], "big") % len(modern)]
            return dict(AUTH_FINGERPRINT_PROFILES[choice]), seed

    return dict(_CHECKOUT_FINGERPRINT), seed


def _checkout_tls_curl_options(*, impersonate: str, seed: str) -> dict[Any, Any]:
    """Build per-account ``curl_options`` for TLS extension order permutation when active."""
    if not seed:
        return {}
    try:
        from ..transport.tls_fingerprint import _curl_extension_order_option, build as _build_tls_fp

        tls_fp = _build_tls_fp(profile=impersonate, seed=seed)
        if not tls_fp.active:
            return {}
        return {_curl_extension_order_option(): tls_fp.extension_order}
    except (ImportError, AttributeError, TypeError, ValueError, RuntimeError):
        return {}


def _apply_checkout_tls_fingerprint(session: Any, *, impersonate: str, seed: str) -> None:
    """Install per-account TLS extension order permutation when supported by the session."""
    if not hasattr(session, "curl_options"):
        return
    extra_opts = _checkout_tls_curl_options(impersonate=impersonate, seed=seed)
    if not extra_opts:
        return
    try:
        existing = getattr(session, "curl_options", None)
        options = dict(existing) if isinstance(existing, dict) else {}
        options.update(extra_opts)
        session.curl_options = options
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return


def _clear_session_cookies(session: Any) -> None:
    """Drop server-accumulated jar cookies (e.g. ``__cf_bm``) before sending account ``Cookie``."""
    cookies = getattr(session, "cookies", None)
    clear_fn = getattr(cookies, "clear", None)
    if callable(clear_fn):
        try:
            clear_fn()
        except (AttributeError, TypeError, RuntimeError):
            pass


def _browser_fingerprint_headers(profile: dict[str, str] | None = None) -> dict[str, str]:
    fp = profile or _CHECKOUT_FINGERPRINT
    headers = {"User-Agent": fp["user_agent"]}
    if fp.get("sec_ch_ua"):
        headers["Sec-CH-UA"] = fp["sec_ch_ua"]
        headers["Sec-CH-UA-Mobile"] = fp.get("sec_ch_ua_mobile") or "?0"
        if fp.get("sec_ch_ua_platform"):
            headers["Sec-CH-UA-Platform"] = fp["sec_ch_ua_platform"]
    return headers


def _normalize_curl_proxy(proxy: str) -> str:
    """Use remote DNS resolution (``socks5h://``) for SOCKS5 proxies under curl_cffi."""
    raw = str(proxy or "").strip()
    if raw.lower().startswith("socks5://"):
        return "socks5h://" + raw[len("socks5://") :]
    return raw


def _new_session(proxy: str = "", *, profile_name: str = "", device_id: str = ""):
    """Create a browser-impersonated Session inheriting the account's browser + TLS fingerprint.

    Uses the exact same ``curl_cffi`` profile and per-device TLS extension order as
    ``_checkout_post`` / ``_checkout_get`` so a single checkout run never mixes
    registration/payment browser identities or unpermuted JA3 signatures. Falls back
    to ``requests.Session`` with matching headers only when ``curl_cffi`` is absent.
    """
    fp, seed = _resolve_checkout_fingerprint(profile_name=profile_name, device_id=device_id)
    if curl_requests is not None:
        try:
            s: Any = curl_requests.Session(impersonate=fp["impersonate"])
            _apply_checkout_tls_fingerprint(s, impersonate=fp["impersonate"], seed=seed)
        except (TypeError, ValueError, RuntimeError):
            s = requests.Session()
    else:
        s = requests.Session()
    if hasattr(s, "trust_env"):
        s.trust_env = False
    s.headers.update(_browser_fingerprint_headers(fp))
    normalized_proxy = _normalize_curl_proxy(proxy)
    if normalized_proxy:
        s.proxies = {"http": normalized_proxy, "https": normalized_proxy}
    return s


def _checkout_headers(
    access_token,
    cookie_header="",
    extra_headers=None,
    *,
    profile: dict[str, str] | None = None,
    profile_name: str = "",
    device_id: str = "",
):
    fp = (
        profile
        or _resolve_checkout_fingerprint(
            profile_name=profile_name,
            device_id=device_id,
            cookie_header=cookie_header,
            extra_headers=extra_headers,
        )[0]
    )
    fp_headers = _browser_fingerprint_headers(fp)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "Referer": endpoints.CHATGPT_ORIGIN,
        **fp_headers,
    }
    if cookie_header:
        headers["Cookie"] = cookie_header
    if extra_headers:
        headers.update(extra_headers)
    if not fp.get("sec_ch_ua"):
        for key in [k for k in headers if str(k).lower().startswith("sec-ch-ua")]:
            headers.pop(key, None)
    # Endpoint-specific headers must not change the TLS/browser pairing.
    headers.update(fp_headers)
    return headers


#: The Checkout *create* path. Only this route needs the ``chatgpt_checkout``
#: Sentinel pair; update/taxes/approve/confirm carry their own gates.
_CHECKOUT_CREATE_PATH = "/backend-api/payments/checkout"


def _checkout_device_id(cookie_header, extra_headers):
    """Resolve the device id the checkout request will present.

    Prefer an explicit ``OAI-Device-Id`` header (the capability/gcash/wallet
    transports set one) and fall back to the account's ``oai-did`` cookie. The
    Sentinel token is device-bound, so a mismatch would invalidate the pair.
    """
    for key, value in (extra_headers or {}).items():
        if str(key).strip().lower() in {"oai-device-id", "oai-device_id"}:
            candidate = str(value or "").strip()
            if candidate:
                return candidate
    for part in str(cookie_header or "").split(";"):
        name, _, value = part.partition("=")
        if name.strip().lower() == "oai-did":
            candidate = value.strip().strip('"')
            if candidate:
                return candidate
    return ""


def _is_checkout_create_url(url):
    return str(url or "").split("?", 1)[0].rstrip("/").endswith(_CHECKOUT_CREATE_PATH)


def _checkout_sentinel_headers(cookie_header, extra_headers, proxy):
    """Advisory ``chatgpt_checkout`` token pair for a Checkout create POST.

    Without both ``openai-sentinel-token`` and ``openai-sentinel-so-token`` the
    create endpoint answers ``400 unusual activity``. Never fatal: a missing
    local runner degrades to no headers so the caller keeps its own retry /
    classification path.
    """
    device_id = _checkout_device_id(cookie_header, extra_headers)
    if not device_id:
        return {}
    try:
        from ..sentinel import checkout_sentinel_headers

        headers = checkout_sentinel_headers(
            device_id=device_id,
            proxy=proxy or "",
            cookie_header=str(cookie_header or ""),
            timeout_seconds=CHATGPT_TIMEOUT,
        )
    except Exception as exc:  # broad-except: compat -- advisory header pair, never fatal
        _LOGGER.warning(
            "checkout sentinel unavailable (%s); checkout create will run without the sentinel pair",
            type(exc).__name__,
        )
        return {}
    if not headers:
        # Empty is the documented "runner missing" answer; log it so a 400
        # unusual-activity on create has a visible cause instead of a silent gap.
        _LOGGER.warning("checkout sentinel minted no headers; checkout create will run without them")
    return headers


_ATTESTATION_ENV_KEYS = (
    "OAI_WEB_DEPLOYMENT_ATTESTATION",
    "MIN_OAICS_ATTESTATION",
    "MIN_GCASH_ATTESTATION",
)
_ATTESTATION_FETCH_ENV_KEYS = ("GPT_ATTESTATION_FETCH", "TURB_ATTESTATION_FETCH")
_ATTESTATION_JSON_RE = re.compile(r'\\?"webDeploymentAttestation\\?"\s*:\s*\\?"([^"\\]+)\\?"')
_ATTESTATION_ALT_RE = re.compile(r"[^A-Za-z0-9]webDeploymentAttestation[=:]\s*[\"']?([A-Za-z0-9._-]+)")
_ATTESTATION_TTL_SECONDS = 1800.0
_ATTESTATION_CACHE_MAX = 64
_ATTESTATION_LOCK = threading.Lock()
_ATTESTATION_CACHE: dict[tuple[str, str], tuple[str, float]] = {}


def _clear_attestation_cache() -> None:
    with _ATTESTATION_LOCK:
        _ATTESTATION_CACHE.clear()


def env_web_deployment_attestation() -> str:
    """Return an explicitly injected ``oai-web-deployment-attestation`` (~1h TTL)."""
    for key in _ATTESTATION_ENV_KEYS:
        value = str(os.environ.get(key) or "").strip()
        if value and "." in value:
            return value
    return ""


def extract_web_deployment_attestation(html: str) -> str:
    """Extract ``webDeploymentAttestation`` from a ChatGPT HTML/RSC page body."""
    if _NATIVE_EXTRACT_WEB_DEPLOYMENT_ATTESTATION is not None and isinstance(html, _NATIVE_SCALAR_TYPES):
        return str(_NATIVE_EXTRACT_WEB_DEPLOYMENT_ATTESTATION(html))
    text = str(html or "")
    for pattern in (_ATTESTATION_JSON_RE, _ATTESTATION_ALT_RE):
        match = pattern.search(text)
        if match:
            value = match.group(1).strip()
            if value and "." in value:
                return value
    return ""


def _html_attestation_fetch_enabled(allow_html_fetch: bool | None) -> bool:
    if allow_html_fetch is not None:
        return bool(allow_html_fetch)
    for key in _ATTESTATION_FETCH_ENV_KEYS:
        token = str(os.environ.get(key) or "").strip().lower()
        if token in {"1", "true", "yes", "on"}:
            return True
    return False


def fetch_web_deployment_attestation(
    proxy: str = "",
    cookie_header: str = "",
    *,
    allow_html_fetch: bool | None = None,
    timeout: int = CHATGPT_TIMEOUT,
    profile_name: str = "",
    device_id: str = "",
) -> str:
    """Resolve ``oai-web-deployment-attestation`` (env override first, opt-in HTML fetch)."""
    direct = env_web_deployment_attestation()
    if direct:
        return direct
    if not _html_attestation_fetch_enabled(allow_html_fetch):
        return ""
    if curl_requests is None:
        return ""
    fp, seed = _resolve_checkout_fingerprint(
        profile_name=profile_name,
        device_id=device_id,
        cookie_header=cookie_header,
    )
    normalized_proxy = _normalize_curl_proxy(proxy)
    cache_key = (normalized_proxy, fp["impersonate"])
    now = time.monotonic()
    with _ATTESTATION_LOCK:
        cached = _ATTESTATION_CACHE.get(cache_key)
        if cached is not None:
            if cached[1] > now:
                return cached[0]
            _ATTESTATION_CACHE.pop(cache_key, None)
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "User-Agent": fp["user_agent"],
    }
    if cookie_header:
        headers["Cookie"] = str(cookie_header)
    proxies = {"http": normalized_proxy, "https": normalized_proxy} if normalized_proxy else None
    tls_opts = _checkout_tls_curl_options(impersonate=fp["impersonate"], seed=seed)
    try:
        if tls_opts:
            response = curl_requests.get(
                endpoints.CHATGPT_ORIGIN,
                headers=headers,
                proxies=proxies,  # pyright: ignore[reportArgumentType]
                timeout=timeout,
                impersonate=fp["impersonate"],
                curl_options=tls_opts,
            )
        else:
            response = curl_requests.get(
                endpoints.CHATGPT_ORIGIN,
                headers=headers,
                proxies=proxies,  # pyright: ignore[reportArgumentType]
                timeout=timeout,
                impersonate=fp["impersonate"],
            )
    except (OSError, RuntimeError, ValueError):
        return ""
    if int(getattr(response, "status_code", 0) or 0) != 200:
        return ""
    token = extract_web_deployment_attestation(str(getattr(response, "text", "") or ""))
    if token:
        with _ATTESTATION_LOCK:
            if len(_ATTESTATION_CACHE) >= _ATTESTATION_CACHE_MAX and cache_key not in _ATTESTATION_CACHE:
                expired = [k for k, (_, exp) in _ATTESTATION_CACHE.items() if exp <= now]
                for k in expired or [next(iter(_ATTESTATION_CACHE))]:
                    _ATTESTATION_CACHE.pop(k, None)
            _ATTESTATION_CACHE[cache_key] = (token, now + _ATTESTATION_TTL_SECONDS)
    return token


def _checkout_attestation_headers(
    cookie_header: str = "",
    extra_headers: dict[str, Any] | None = None,
    proxy: str = "",
    *,
    allow_html_fetch: bool | None = None,
    profile_name: str = "",
    device_id: str = "",
) -> dict[str, str]:
    """Advisory ``oai-web-deployment-attestation`` header for OAICS checkout calls."""
    for key, value in (extra_headers or {}).items():
        if str(key).strip().lower() == "oai-web-deployment-attestation" and str(value or "").strip():
            return {}
    token = fetch_web_deployment_attestation(
        proxy=proxy or "",
        cookie_header=str(cookie_header or ""),
        allow_html_fetch=allow_html_fetch,
        profile_name=profile_name,
        device_id=device_id,
    )
    return {"oai-web-deployment-attestation": token} if token else {}


def _checkout_post(
    url,
    json_body,
    access_token,
    cookie_header="",
    proxy="",
    timeout=30,
    extra_headers=None,
    *,
    session: Any | None = None,
    profile_name: str = "",
    device_id: str = "",
):
    """Execute a ChatGPT checkout POST inheriting the account's browser fingerprint.

    When ``session`` is omitted, uses the functional ``curl_cffi`` API to avoid
    cross-account ``__cf_bm`` cookie sharing. Single-account clients (such as
    ``CustomCheckoutProtocolClient``) may pass a dedicated per-instance
    ``session`` to reuse TCP/TLS Keep-Alive while clearing server-accumulated jar
    cookies before each request.
    """
    if session is None and curl_requests is None:
        raise RuntimeError("curl_cffi is required for Checkout browser impersonation")
    fp, seed = _resolve_checkout_fingerprint(
        profile_name=profile_name,
        device_id=device_id,
        cookie_header=cookie_header,
        extra_headers=extra_headers,
    )
    headers = _checkout_headers(access_token, cookie_header, extra_headers, profile=fp)
    if _is_checkout_create_url(url):
        for name, value in _checkout_sentinel_headers(cookie_header, extra_headers, proxy).items():
            headers.setdefault(name, value)
        for name, value in _checkout_attestation_headers(
            cookie_header,
            extra_headers,
            proxy,
            profile_name=fp["impersonate"],
            device_id=seed,
        ).items():
            headers.setdefault(name, value)
    headers["Content-Type"] = "application/json"
    normalized_proxy = _normalize_curl_proxy(proxy)
    proxies = {"http": normalized_proxy, "https": normalized_proxy} if normalized_proxy else None
    if session is not None:
        _clear_session_cookies(session)
        req_kwargs: dict[str, Any] = {
            "json": json_body,
            "headers": headers,
            "timeout": timeout,
        }
        if proxies and not getattr(session, "proxies", None):
            req_kwargs["proxies"] = proxies
        if hasattr(session, "curl_options"):
            req_kwargs["impersonate"] = fp["impersonate"]
        return session.post(url, **req_kwargs)
    assert curl_requests is not None
    tls_opts = _checkout_tls_curl_options(impersonate=fp["impersonate"], seed=seed)
    if tls_opts:
        return curl_requests.post(
            url,
            json=json_body,
            headers=headers,
            proxies=proxies,  # pyright: ignore[reportArgumentType]
            timeout=timeout,
            impersonate=fp["impersonate"],
            curl_options=tls_opts,
        )
    return curl_requests.post(
        url,
        json=json_body,
        headers=headers,
        # curl_cffi's ProxySpec is an invariant dict alias, so Pyright rejects the
        # dict[str, str] the API actually accepts.
        proxies=proxies,  # pyright: ignore[reportArgumentType]
        timeout=timeout,
        impersonate=fp["impersonate"],
    )


def _checkout_get(
    url,
    access_token,
    cookie_header="",
    proxy="",
    timeout=30,
    extra_headers=None,
    *,
    session: Any | None = None,
    profile_name: str = "",
    device_id: str = "",
):
    """Read a custom Checkout session without accumulating unrelated cookies."""
    if session is None and curl_requests is None:
        raise RuntimeError("curl_cffi is required for Checkout browser impersonation")
    fp, seed = _resolve_checkout_fingerprint(
        profile_name=profile_name,
        device_id=device_id,
        cookie_header=cookie_header,
        extra_headers=extra_headers,
    )
    headers = _checkout_headers(access_token, cookie_header, extra_headers, profile=fp)
    normalized_proxy = _normalize_curl_proxy(proxy)
    proxies = {"http": normalized_proxy, "https": normalized_proxy} if normalized_proxy else None
    if session is not None:
        _clear_session_cookies(session)
        req_kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": timeout,
        }
        if proxies and not getattr(session, "proxies", None):
            req_kwargs["proxies"] = proxies
        if hasattr(session, "curl_options"):
            req_kwargs["impersonate"] = fp["impersonate"]
        return session.get(url, **req_kwargs)
    assert curl_requests is not None
    tls_opts = _checkout_tls_curl_options(impersonate=fp["impersonate"], seed=seed)
    if tls_opts:
        return curl_requests.get(
            url,
            headers=headers,
            proxies=proxies,  # pyright: ignore[reportArgumentType]
            timeout=timeout,
            impersonate=fp["impersonate"],
            curl_options=tls_opts,
        )
    return curl_requests.get(
        url,
        headers=headers,
        # same invariant-alias false positive as _checkout_post
        proxies=proxies,  # pyright: ignore[reportArgumentType]
        timeout=timeout,
        impersonate=fp["impersonate"],
    )


# ─── 代理工具 ──────────────────────────────────────────────────────────────────


def _compact_diagnostic(value: Any, limit: int = 180) -> str:
    if (
        _NATIVE_COMPACT_DIAGNOSTIC is not None
        and isinstance(value, _NATIVE_SCALAR_TYPES)
        and isinstance(limit, (int, float))
    ):
        return str(_NATIVE_COMPACT_DIAGNOSTIC(value, limit))
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text if len(text) <= limit else text[: limit - 3] + "..."
