"""Shared failure classification for batch-safe account handling.

分类词汇（各 FailureClass 的标记、硬停标记、优先序）的**单一事实源**是
``sms_tool/failure_registry.py``——本模块保留全部公共元组名与
``classify_error``/``is_terminal_registration_error`` 语义，但每个元组都从
注册表派生（2026-09-12 扫描：新增一种失败曾要改 3-5 个文件，现在只改注册表）。
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from .account_terminal import text_has_account_deactivated
from .failure_registry import FAILURE_CLASSES, TERMINAL_ERROR_MARKERS as _TERMINAL_MARKERS
from .native_loader import load_native_module

_NATIVE_ERROR_CLASSIFICATION = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.error_classification", "RUST_ANYTHING_UNIT_ERROR_CLASSIFICATION"
)
_NATIVE_CLASSIFY_ERROR = getattr(_NATIVE_ERROR_CLASSIFICATION, "classify_error", None)
_NATIVE_IS_TERMINAL = getattr(_NATIVE_ERROR_CLASSIFICATION, "is_terminal_registration_error", None)
_NATIVE_INPUT_TYPES = (str, dict, type(None), bool, int, float, list)

_NATIVE_PROXY_EDGE_PROBE = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.proxy_edge_probe", "RUST_ANYTHING_UNIT_PROXY_EDGE_PROBE"
)
_NATIVE_CLASSIFY_EDGE_RESPONSE = getattr(_NATIVE_PROXY_EDGE_PROBE, "classify_edge_response", None)
_NATIVE_CLASSIFY_EDGE_CHALLENGE = getattr(_NATIVE_PROXY_EDGE_PROBE, "classify_edge_challenge", None)
_UNSET = object()

# 注册表顺序即匹配优先序（cancelled 最先）。以下公共元组名被多个模块与测试
# 直接引用，作为兼容视图保留。
(
    _CANCELLED_CLASS,
    _INTERNAL_CLASS,
    _CONFIGURATION_CLASS,
    _ACCOUNT_CLASS,
    _MAILBOX_CLASS,
    _RATE_LIMIT_CLASS,
    _NETWORK_CLASS,
    _AUTH_STATE_CLASS,
    _UPI_PAYMENT_CLASS,
) = FAILURE_CLASSES

UPI_PAYMENT_ERROR_MARKERS = _UPI_PAYMENT_CLASS.markers

NETWORK_ERROR_MARKERS = _NETWORK_CLASS.markers

ACCOUNT_ERROR_MARKERS = _ACCOUNT_CLASS.markers

MAILBOX_ERROR_MARKERS = _MAILBOX_CLASS.markers

AUTH_STATE_ERROR_MARKERS = _AUTH_STATE_CLASS.markers

RATE_LIMIT_ERROR_MARKERS = _RATE_LIMIT_CLASS.markers

CANCELLED_ERROR_MARKERS = _CANCELLED_CLASS.markers

# A transport failure that escapes to the unexpected-exception handler is
# wrapped as ``registration_internal_error:<Type>:<msg>``, and because INTERNAL
# is tested before NETWORK the wrapper used to win -- demoting a retryable
# network error to a terminal-looking internal one. Observed 2026-09-12:
# ``registration_internal_error:RuntimeError:Failed to perform, curl: (35) ...``
# was recorded as ``internal`` (not retryable) although its own text classifies
# as ``network`` (retryable).
#
# Only *curl error codes* may demote ``internal``, and that restriction is the
# whole point: the generic network markers ("connection", "timeout", "proxy",
# "dns") also occur inside genuine Python exception text --
# ``NameError: name 'connection_pool' is not defined`` is a bug, and answering
# "retry the network" to it is worse than leaving it internal. A curl code
# cannot appear in a Python exception message, so it is unambiguous.
#
# Derived from NETWORK_ERROR_MARKERS rather than hardcoded, so adding a new
# ``curl: (NN)`` marker automatically extends the demotion.
CURL_TRANSPORT_MARKERS = tuple(marker for marker in NETWORK_ERROR_MARKERS if marker.startswith("curl:"))

# Bare transport vocabulary ("timeout", "connection", "proxy", ...). These are
# substrings of stage-scoped failure codes, and NETWORK is tested before
# AUTH_STATE/ACCOUNT/... in the registry order, so a code such as
# ``browser_profile_submit_timeout`` was answered as ``network`` even though the
# browser lane pins it as ``auth_state`` (``session._browser_failure_class``
# matches ``profile_``). Both classes are retryable, so the retry semantics never
# differed -- but a shared classifier that disagrees with the lane-specific one
# is how the next real divergence goes unnoticed.
#
# Derived from NETWORK_ERROR_MARKERS: a marker that is a single bare word is
# generic vocabulary, while a compound token (``curl: (35)``,
# ``session_circuit_open``, ``connection reset``, ``winerror 10060``) names a
# specific condition and stays decisive on its own.
GENERIC_TRANSPORT_MARKERS = tuple(marker for marker in NETWORK_ERROR_MARKERS if marker.isalpha())

INTERNAL_ERROR_MARKERS = _INTERNAL_CLASS.markers

#: Exception types that mean "code or contract defect", never "network".
#:
#: The stage executors label an escaping exception by its *type*: a type in this
#: tuple becomes ``{stage}_internal:<Type>:<msg>`` (terminal, never retried),
#: every other exception becomes ``{stage}_transport:<msg>`` and is handed to the
#: marker vocabulary above. The tuple therefore has to agree with
#: ``INTERNAL_ERROR_MARKERS`` in both directions -- a type listed here with no
#: matching marker gets retried as transport, and a type missing here has its
#: defect retried as network. Both were observed before 2026-09-12 (see the
#: ``CURL_TRANSPORT_MARKERS`` note for the ``RuntimeError`` case).
#:
#: Owned here rather than in the three call sites --
#: ``registration.handlers._run_stage``,
#: ``registration.bootstrap_stages.run_bootstrap`` and
#: ``payment.batch._worker_exception_row`` -- because three copies had already
#: drifted apart in review, each with a comment telling the next reader to keep
#: it in sync with the other two. ``tests/governance/test_internal_exception_owner.py``
#: fails when a caller re-inlines the tuple.
INTERNAL_EXCEPTION_TYPES: tuple[type[BaseException], ...] = (
    NameError,
    AttributeError,
    ImportError,
    KeyError,
    TypeError,
    IndexError,
    UnboundLocalError,
    NotImplementedError,
    RecursionError,
)

CONFIGURATION_ERROR_MARKERS = _CONFIGURATION_CLASS.markers

# Hard stops: retrying cannot change the outcome. Kept beside classify_error
# because this is pure classification -- the transport layer needs it and must
# not import registration policy to get it. 单一事实源在 failure_registry。
TERMINAL_ERROR_MARKERS = _TERMINAL_MARKERS

SOCKET_RESET_MARKERS: tuple[str, ...] = (
    "curl: (35)",
    "connection was reset",
    "connection closed abruptly",
    "ssl_connect",
    "ssl_error_syscall",
    "broken pipe",
    "unexpected eof",
)


def is_socket_reset_error(error: Any) -> bool:
    """True when the transport failed on a peer/TLS socket reset before HTTP reply."""
    lowered = str(error or "").strip().lower()
    return any(marker in lowered for marker in SOCKET_RESET_MARKERS)


def error_text(value) -> str:
    if isinstance(value, dict):
        parts = []
        for key in ("error", "error_code", "message", "body", "status", "scan_status", "quota_status"):
            item = value.get(key)
            if item:
                parts.append(str(item))
        for key in ("refresh", "oauth", "relogin", "token_probe"):
            item = value.get(key)
            if isinstance(item, dict):
                parts.append(error_text(item))
        if not parts:
            try:
                parts.append(json.dumps(value, ensure_ascii=False, default=str)[:1000])
            except Exception:
                pass
        return " ".join(parts).lower()
    return str(value or "").lower()


def classify_error(value) -> str:
    if _NATIVE_CLASSIFY_ERROR is not None and isinstance(value, _NATIVE_INPUT_TYPES):
        try:
            return _NATIVE_CLASSIFY_ERROR(value)
        except TypeError:
            pass
    text = error_text(value)
    # See CURL_TRANSPORT_MARKERS: a wrapped transport failure is still a
    # transport failure, but only a curl code is allowed to prove it.
    internal_match = any(marker in text for marker in INTERNAL_ERROR_MARKERS)
    curl_match = any(marker in text for marker in CURL_TRANSPORT_MARKERS)
    generic_network_only = False
    for cls in FAILURE_CLASSES:
        if cls.code == "internal":
            # internal 的例外 demotion（curl 码证明 transport）仍在此实现。
            if internal_match and not curl_match:
                return "internal"
            continue
        hits = [marker for marker in cls.markers if marker in text]
        if not hits:
            continue
        if cls.code == "network" and all(marker in GENERIC_TRANSPORT_MARKERS for marker in hits):
            # See GENERIC_TRANSPORT_MARKERS. A bare transport word is the
            # weakest evidence in the registry, so remember it and let the
            # stage-scoped classes be tested first; it still wins when nothing
            # more specific matched.
            generic_network_only = True
            continue
        return cls.code
    if generic_network_only:
        return "network"
    return "unknown"


def is_terminal_registration_error(value) -> bool:
    """True when the error is a hard stop: no retry can change the outcome.

    Pure classification, so it lives here instead of in ``registration_policy``.
    That is what lets the transport layer (``http_client``) consult it without
    a top-level import back edge into the policy layer.
    """
    if _NATIVE_IS_TERMINAL is not None and isinstance(value, _NATIVE_INPUT_TYPES):
        try:
            return _NATIVE_IS_TERMINAL(value)
        except TypeError:
            pass
    return any(marker in error_text(value) for marker in TERMINAL_ERROR_MARKERS)


# ─── Pure ChatGPT/Cloudflare edge response & challenge classification ───────

CLEAN = "clean"
BLOCKED = "blocked"
DEGRADED = "degraded"
DEAD = "dead"
STATUSES = (CLEAN, BLOCKED, DEGRADED, DEAD)

_CHALLENGE_MARKERS = (
    "cf-chl",
    "cf_chl",
    "cf-mitigated",
    "challenge-platform",
    "just a moment",
    "attention required",
    "enable javascript and cookies to continue",
)
_BODY_LIMIT = 65536

EDGE_CHALLENGE = "challenge"
EDGE_NOT_CHALLENGE = "not_challenge"
EDGE_UNKNOWN = "unknown"
EDGE_CHALLENGE_VERDICTS = (EDGE_CHALLENGE, EDGE_NOT_CHALLENGE, EDGE_UNKNOWN)


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _header_text(headers: Mapping[str, Any] | Sequence[tuple[str, str]] | None) -> str:
    if not headers:
        return ""
    items = headers.items() if isinstance(headers, Mapping) else headers
    try:
        return " ".join(f"{name}:{value}" for name, value in items).lower()
    except (AttributeError, TypeError, ValueError):
        return ""


def classify_edge_response(
    status_code: int,
    body: str = "",
    headers: Mapping[str, Any] | Sequence[tuple[str, str]] | None = None,
    *,
    _native_fn: Any = _UNSET,
) -> str:
    """Map an HTTP reply from the ChatGPT edge to a verdict status (pure/total)."""
    native_fn = _NATIVE_CLASSIFY_EDGE_RESPONSE if _native_fn is _UNSET else _native_fn
    if (
        native_fn is not None
        and (status_code is None or isinstance(status_code, (int, float, str, bool)))
        and (body is None or isinstance(body, str))
        and (headers is None or type(headers) in (dict, list, tuple))
    ):
        return native_fn(status_code, body, headers)
    code = _as_int(status_code)
    if code <= 0:
        return DEAD
    text = str(body or "")[:_BODY_LIMIT].lower()
    headers_text = _header_text(headers)
    challenge = any(marker in text for marker in _CHALLENGE_MARKERS) or any(
        marker in headers_text for marker in _CHALLENGE_MARKERS
    )
    if code == 403:
        return BLOCKED
    if challenge and code >= 400:
        return BLOCKED
    if 200 <= code < 400:
        return CLEAN
    if code in (401, 429):
        return CLEAN
    if 500 <= code < 600:
        return DEGRADED
    if 400 <= code < 500:
        return DEGRADED
    return DEGRADED


def _response_status_code(response: Any) -> int:
    try:
        return _as_int(getattr(response, "status_code", 0))
    except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
        return 0


def _response_body_text(response: Any, limit: int) -> str:
    try:
        content = getattr(response, "content", None)
    except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
        content = None
    if isinstance(content, (bytes, bytearray)):
        return bytes(content[:limit]).decode("utf-8", "replace")
    try:
        text = getattr(response, "text", None)
    except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
        text = None
    if isinstance(text, str):
        return text[:limit]
    return ""


def _response_headers(response: Any):
    try:
        headers = getattr(response, "headers", None)
    except (AttributeError, RuntimeError, TypeError, ValueError, OSError):
        return None
    return headers if isinstance(headers, (Mapping, list, tuple)) else None


def classify_edge_challenge(
    status_code: int,
    body: str = "",
    headers: Mapping[str, Any] | Sequence[tuple[str, str]] | None = None,
    *,
    _native_fn: Any = _UNSET,
) -> str:
    """Fused pure classification of an in-flow ``403``/``429`` edge challenge."""
    native_fn = _NATIVE_CLASSIFY_EDGE_CHALLENGE if _native_fn is _UNSET else _native_fn
    if (
        native_fn is not None
        and (status_code is None or isinstance(status_code, (int, float, str, bool)))
        and (body is None or isinstance(body, str))
        and (headers is None or type(headers) in (dict, list, tuple))
    ):
        return str(native_fn(status_code, body, headers))
    code = _as_int(status_code)
    if code not in (403, 429):
        return EDGE_UNKNOWN
    text = str(body or "")
    if text_has_account_deactivated(text):
        return EDGE_NOT_CHALLENGE
    if classify_edge_response(code, text, headers) == BLOCKED:
        return EDGE_CHALLENGE
    return EDGE_NOT_CHALLENGE


def edge_challenge_verdict(response: Any, *, body_limit: int = 4096) -> str:
    """Decide whether an in-flow ``403``/``429`` is an exit-level CF challenge."""
    status = _response_status_code(response)
    if status not in (403, 429):
        return EDGE_UNKNOWN
    body = _response_body_text(response, max(0, int(body_limit or 0)))
    return classify_edge_challenge(status, body, _response_headers(response))
