"""Read-only OpenAI-edge reachability probe for a single proxy.

Why this exists
---------------
Two different questions were being answered by one signal:

* **"can this proxy carry traffic?"** — ``Socks5Server``'s health probe opens a
  TCP/TLS tunnel to ``cloudflare.com:443`` and closes it.  It never sends an
  HTTP request, so an exit that Cloudflare answers with a **403 challenge for
  ``chatgpt.com``** is still reported healthy.
* **"will ChatGPT actually serve this exit?"** — only
  ``registration_preflight.registration_network_preflight`` answers it, and only
  per account, so a batch discovers a blocked pool entry by burning a preflight
  slot rather than before the run.

This module extracts that second question into one read-only probe an operator
tool can run over a whole pool first.  It performs a single anonymous ``GET`` to
the ChatGPT login edge, classifies the reply, and **never raises and never
mutates state** -- no mailbox, no account, no checkout.

Verdict vocabulary
------------------
``clean``     the edge served the request (200/3xx), or reached the origin and
              answered 401/429.  This is the only status a registration pool
              should be built from.
``blocked``   the edge refused with 403, or returned an HTML challenge
              (``cf-chl`` / "Just a moment" / ``cf-mitigated: challenge``).
              Reachable but useless for registration.
``degraded``  reached something, but neither clean nor an explicit refusal
              (e.g. 5xx).  Treat as unusable until re-measured.
``dead``      the transport failed (connect/TLS/timeout); the proxy cannot
              serve anything.

Credentials never leave this module: an :class:`EdgeVerdict` carries the
*redacted* proxy URL, never the raw one.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .entry import normalize_proxy_url, redact_proxy_url
from ..transport import endpoints
from ..kernel.error_classification import (
    BLOCKED as BLOCKED,
    CLEAN as CLEAN,
    DEAD as DEAD,
    DEGRADED as DEGRADED,
    EDGE_CHALLENGE as EDGE_CHALLENGE,
    EDGE_CHALLENGE_VERDICTS as EDGE_CHALLENGE_VERDICTS,
    EDGE_NOT_CHALLENGE as EDGE_NOT_CHALLENGE,
    EDGE_UNKNOWN as EDGE_UNKNOWN,
    STATUSES as STATUSES,
    _BODY_LIMIT as _BODY_LIMIT,
    _CHALLENGE_MARKERS as _CHALLENGE_MARKERS,
    _NATIVE_CLASSIFY_EDGE_CHALLENGE as _NATIVE_CLASSIFY_EDGE_CHALLENGE,
    _NATIVE_CLASSIFY_EDGE_RESPONSE as _NATIVE_CLASSIFY_EDGE_RESPONSE,
    _NATIVE_PROXY_EDGE_PROBE as _NATIVE_PROXY_EDGE_PROBE,
    _as_int,
    classify_edge_challenge as _kernel_classify_edge_challenge,
    classify_edge_response as _kernel_classify_edge_response,
    edge_challenge_verdict as edge_challenge_verdict,
)

#: The registration entry page.  It is Cloudflare-fronted, so an exit that can
#: reach it is a plausible registration exit; a CF block shows up as 403/challenge
#: here rather than only at account creation.
CHATGPT_LOGIN_PATH = "/login"
#: Checkout admission path an anonymous probe can hit without a session.  A real
#: frontend reaches it during the payment flow; a non-CF <500 reply means the
#: exit can enter that flow.
CHATGPT_CHECKOUT_PATH = "/backend-api/payments/checkout"
DEFAULT_CHAT_BASE = endpoints.CHATGPT_BASE
DEFAULT_TIMEOUT = 15.0
PROBE_IMPERSONATE = "chrome146"


@dataclass(frozen=True)
class EdgeVerdict:
    """One proxy's anonymous reachability of the ChatGPT edge.

    ``proxy`` is always redacted (``***:***`` credentials) so the verdict is
    safe to log, print or persist.
    """

    proxy: str
    status: str
    http_status: int = 0
    blocked_by_cloudflare: bool = False
    error: str = ""
    elapsed_ms: int = 0

    @property
    def ok(self) -> bool:
        return self.status == CLEAN

    def to_dict(self) -> dict[str, Any]:
        return {
            "proxy": self.proxy,
            "status": self.status,
            "http_status": self.http_status,
            "blocked_by_cloudflare": self.blocked_by_cloudflare,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
        }


def classify_edge_response(
    status_code: int,
    body: str = "",
    headers: Mapping[str, Any] | Sequence[tuple[str, str]] | None = None,
) -> str:
    """Map an HTTP reply from the ChatGPT edge to a verdict status."""
    return _kernel_classify_edge_response(
        status_code,
        body,
        headers,
        _native_fn=_NATIVE_CLASSIFY_EDGE_RESPONSE,
    )


def classify_edge_challenge(
    status_code: int,
    body: str = "",
    headers: Mapping[str, Any] | Sequence[tuple[str, str]] | None = None,
) -> str:
    """Fused pure classification of an in-flow ``403``/``429`` edge challenge."""
    return _kernel_classify_edge_challenge(
        status_code,
        body,
        headers,
        _native_fn=_NATIVE_CLASSIFY_EDGE_CHALLENGE,
    )


def probe_openai_edge(
    proxy: str,
    *,
    chat_base: str = DEFAULT_CHAT_BASE,
    timeout: float = DEFAULT_TIMEOUT,
    impersonate: str = PROBE_IMPERSONATE,
    path: str = CHATGPT_LOGIN_PATH,
) -> EdgeVerdict:
    """Send one anonymous GET to a ChatGPT/OpenAI edge path through ``proxy``.

    ``path`` defaults to the login page; callers probing *checkout admission*
    pass ``/backend-api/payments/checkout`` so the verdict answers "can this
    exit enter the payment flow" rather than only "is the login edge up".

    Never raises; a transport failure becomes :data:`DEAD`.  ``proxy=""`` probes
    the direct egress.  The returned verdict carries a redacted URL.
    """
    value = normalize_proxy_url(proxy)
    target = str(chat_base or DEFAULT_CHAT_BASE).rstrip("/") + (str(path or "").strip() or CHATGPT_LOGIN_PATH)
    redacted = redact_proxy_url(value) if value else "DIRECT"
    started = time.monotonic()

    def _verdict(status: str, *, http_status: int = 0, blocked: bool = False, error: str = "") -> EdgeVerdict:
        return EdgeVerdict(
            proxy=redacted,
            status=status,
            http_status=http_status,
            blocked_by_cloudflare=blocked,
            error=error,
            elapsed_ms=_as_int((time.monotonic() - started) * 1000),
        )

    # Function-local on purpose (counted by ``scripts/delayed_import_ratchet.py``):
    # ``promotion_batch`` imports this module at top level and curl_cffi is a heavy
    # optional dependency.  Deferring it keeps that importer chain free of curl_cffi
    # and lets the probe degrade to ``dead`` with a named reason instead of failing
    # at import time.
    try:
        from curl_cffi import requests as curl_requests
    except Exception:
        return _verdict(DEAD, error="curl_cffi_unavailable")

    session = None
    try:
        session = curl_requests.Session(impersonate=impersonate)
        session.trust_env = False
        if value:
            session.proxies = {"http": value, "https": value}
        response = session.get(
            target,
            headers={
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Sec-Fetch-Dest": "document",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "none",
                "Upgrade-Insecure-Requests": "1",
            },
            timeout=max(1.0, float(timeout or DEFAULT_TIMEOUT)),
            allow_redirects=False,
        )
    except Exception as exc:
        return _verdict(DEAD, error=f"{type(exc).__name__}")
    finally:
        try:
            if session is not None:
                session.close()
        except Exception:
            pass

    status_code = _as_int(getattr(response, "status_code", 0))
    try:
        body = str(getattr(response, "text", "") or "")
    except Exception:
        body = ""
    try:
        headers: Any = dict(getattr(response, "headers", {}) or {})
    except Exception:
        headers = {}
    status = classify_edge_response(status_code, body, headers)
    return _verdict(status, http_status=status_code, blocked=status == BLOCKED)


def edge_health(proxy: str, timeout: float = DEFAULT_TIMEOUT) -> tuple[bool, str]:
    """Adapt :func:`probe_openai_edge` to the SOCKS5 pool's health contract.

    The pool treats an upstream as healthy only when the edge serves it; a
    Cloudflare block, a 5xx or a dead transport is a failure, with a short,
    credential-free detail string for the shared tracker's ``last_error``.
    Formatting the detail lives here so ``proxy_pool`` needs no import of this
    module (it keeps its zero-runtime-import design and takes the callable by
    injection instead).
    """
    verdict = probe_openai_edge(proxy, timeout=timeout)
    if verdict.status == CLEAN:
        return True, ""
    detail = f"edge:{verdict.status}"
    if verdict.http_status:
        detail += f":http_{verdict.http_status}"
    if verdict.blocked_by_cloudflare:
        detail += ":cloudflare"
    return False, detail


__all__ = [
    "BLOCKED",
    "CHATGPT_LOGIN_PATH",
    "CLEAN",
    "DEAD",
    "DEFAULT_CHAT_BASE",
    "DEFAULT_TIMEOUT",
    "DEGRADED",
    "EdgeVerdict",
    "STATUSES",
    "classify_edge_challenge",
    "classify_edge_response",
    "edge_health",
    "probe_openai_edge",
]
