"""Account-less (T0) protocol-payment canary.

The batch canary in :mod:`.batch` burns real accounts: it runs the first N rows
and pauses the batch when they fail. This module is the other half — a probe
that needs **no account and no card** and can run every 10–30 minutes to answer
"is the synthetic part of the chain still alive?":

* ``egress``      the candidate proxy reaches chatgpt.com and reports a country,
* ``sentinel``    a checkout sentinel token pair can still be minted,
* ``auth_shape``  anonymous ``checkout/taxes`` and ``checkout/confirm`` answer
                  401/403 (the paths exist and Cloudflare is not challenging),
* ``stripe_api``  ``api.stripe.com`` answers 401 anonymously (egress reaches Stripe),
* ``stripe_js``   the live Stripe.js build salt still matches the pinned one.

A 200 on an anonymous endpoint is a **failure** (the auth gate or the path
changed); a 0 / 5xx is ``unknown`` (transport or upstream hiccup). ``unknown``
counts as a failure too -- an unproven chain is not a working chain, and
reporting it green is what let a dead exit sit in the pool.
Every check reports only status codes, booleans and the credential-free proxy
label — never a token, a cookie or a credential.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from .protocol_pay_common import STRIPE_JS_BUILD
from .stripe_js import check_build_drift
from ..transport import endpoints

_ANON_OK = frozenset({401, 403})
_CHECK_NAMES = ("egress", "sentinel", "auth_shape", "stripe_api", "stripe_js")


def _status(response: Any) -> int:
    try:
        return int(getattr(response, "status_code", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _text(response: Any) -> str:
    return str(getattr(response, "text", "") or "")


def _default_get(proxy: str, timeout: int) -> Callable[[str], Any]:
    from .wire import _new_session  # function-local: keeps curl_cffi off the import path

    session = _new_session(proxy)

    def _get(url: str) -> Any:
        return session.get(url, timeout=timeout)

    return _get


def _default_post(proxy: str, timeout: int) -> Callable[[str], Any]:
    from .wire import _new_session

    session = _new_session(proxy)

    def _post(url: str) -> Any:
        return session.post(url, json={}, timeout=timeout)

    return _post


def _check_egress(proxy: str, timeout: int, probe: Callable[..., Any] | None) -> dict[str, Any]:
    if probe is None:
        from ..paypal.proxy import probe_proxy as probe  # function-local: layer-4 adapter

    try:
        result = probe(proxy, expected_country="", stage="canary", timeout=timeout)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "status": "error", "error": type(exc).__name__}
    ok = bool(getattr(result, "ok", False))
    return {
        "ok": ok,
        "status": "ok" if ok else "fail",
        "country": str(getattr(result, "country_code", "") or ""),
        "error": str(getattr(result, "error", "") or "")[:120],
    }


def _check_sentinel(proxy: str, timeout: int, mint: Callable[..., Mapping[str, str]] | None) -> dict[str, Any]:
    if mint is None:
        from ..sentinel import checkout_sentinel_headers as mint  # function-local: provider layer

    try:
        headers = dict(mint(device_id=str(uuid.uuid4()), proxy=proxy, cookie_header="", timeout_seconds=timeout))
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "status": "fail", "error": type(exc).__name__}
    keys = sorted(key for key in headers if key.lower().startswith("openai-sentinel"))
    return {"ok": bool(keys), "status": "ok" if keys else "fail", "headers": keys}


def _check_auth_shape(get: Callable[[str], Any], post: Callable[[str], Any]) -> dict[str, Any]:
    targets = (
        ("taxes", endpoints.CHATGPT_CHECKOUT_TAXES, post),
        ("confirm", endpoints.CHATGPT_CHECKOUT_CONFIRM, post),
    )
    rows: dict[str, Any] = {}
    ok = True
    for name, url, call in targets:
        try:
            status = _status(call(url))
        except (OSError, RuntimeError, ValueError) as exc:
            rows[name] = {"status_code": 0, "verdict": "unknown", "error": type(exc).__name__}
            continue
        if status in _ANON_OK:
            verdict = "ok"
        elif status == 200:
            verdict = "fail"
            ok = False
        else:
            verdict = "unknown"
        rows[name] = {"status_code": status, "verdict": verdict}
    return {"ok": ok, "status": "ok" if ok else "fail", "endpoints": rows}


def _check_stripe_api(get: Callable[[str], Any]) -> dict[str, Any]:
    try:
        status = _status(get(endpoints.STRIPE_PAYMENT_METHODS))
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "status": "unknown", "status_code": 0, "error": type(exc).__name__}
    if status in _ANON_OK:
        verdict = "ok"
    elif status == 200:
        verdict = "fail"
    else:
        verdict = "unknown"
    return {"ok": verdict == "ok", "status": verdict, "status_code": status}


def _check_stripe_js(get: Callable[[str], Any], pinned: str) -> dict[str, Any]:
    try:
        report = check_build_drift(_text(get(f"{endpoints.STRIPE_JS_ORIGIN}/v3/")), pinned)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "status": "unknown", "error": type(exc).__name__}
    verdict = "ok" if report["ok"] else ("drift" if report["drift"] else "unknown")
    return {"ok": report["ok"], "status": verdict, "pinned": report["pinned"], "live": report["live"]}


def run_t0(
    *,
    proxy: str = "",
    timeout: int = 12,
    pinned_build: str = STRIPE_JS_BUILD,
    http_get: Callable[[str], Any] | None = None,
    http_post: Callable[[str], Any] | None = None,
    sentinel_mint: Callable[..., Mapping[str, str]] | None = None,
    egress_probe: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Run the five account-less checks; ``ok`` is false on any ``fail`` or ``unknown``."""
    get = http_get or _default_get(proxy, timeout)
    post = http_post or _default_post(proxy, timeout)
    checks = {
        "egress": _check_egress(proxy, timeout, egress_probe),
        "sentinel": _check_sentinel(proxy, timeout, sentinel_mint),
        "auth_shape": _check_auth_shape(get, post),
        "stripe_api": _check_stripe_api(get),
        "stripe_js": _check_stripe_js(get, pinned_build),
    }
    failed = [name for name in _CHECK_NAMES if checks[name].get("status") in {"fail", "drift", "unknown"}]
    unknown = [name for name in _CHECK_NAMES if checks[name].get("status") == "unknown"]
    return {
        "tier": "T0",
        "ok": not failed,
        "failed": failed,
        "unknown": unknown,
        "checks": checks,
    }


def format_report(report: Mapping[str, Any]) -> str:
    lines = [f"payment canary {report.get('tier', 'T0')}: {'OK' if report.get('ok') else 'FAIL'}"]
    for name in _CHECK_NAMES:
        check = (report.get("checks") or {}).get(name) or {}
        lines.append(
            f"  {name:11s} {check.get('status', '?'):8s} {json.dumps({k: v for k, v in check.items() if k != 'status'}, ensure_ascii=False)}"
        )
    return "\n".join(lines)


__all__ = ["format_report", "run_t0"]
