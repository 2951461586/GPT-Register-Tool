"""PayPal PPLinkExtractor stage functions (split out of ``paypal/extract.py``)."""

from __future__ import annotations

from ..payment.wire import _compact_diagnostic
from ..payment.wire import _normalize_curl_proxy
from typing import Any
import uuid

from ..proxy.entry import normalize_proxy_url


from .proxy import (
    probe_proxy,
    redact_proxy_url,
    rotate_proxy_session as rotate_stage_proxy_session,
)

from ..transport import endpoints


def build_stage_session(ext, proxy: str, *, new_session: Any) -> Any:
    normalized = _normalize_curl_proxy(normalize_proxy_url(proxy))
    try:
        return new_session(
            normalized,
            profile_name=ext.fingerprint_profile,
            device_id=ext.device_id,
        )
    except TypeError:
        return new_session(normalized)


def reset_stripe_context(ext) -> None:
    ext.stripe_js_id = str(uuid.uuid4())
    ext.elements_session_id = f"elements_session_{uuid.uuid4().hex[:11]}"
    ext.elements_session_config_id = str(uuid.uuid4())


def reset_workflow_context(ext) -> None:
    ext._reset_stripe_context()
    ext.close()
    ext.proxy_exits = {}
    ext.promotion_applied = False
    ext._active_stage = ""


def approve_session(ext) -> Any:
    normalized_proxy = _normalize_curl_proxy(normalize_proxy_url(ext.approve_proxy))
    ext.approve_proxy = normalized_proxy
    session = ext._chatgpt_session
    if session is None:
        session = ext._build_stage_session(normalized_proxy)
        ext._chatgpt_session = session
    elif hasattr(session, "proxies"):
        session.proxies = {"http": normalized_proxy, "https": normalized_proxy} if normalized_proxy else {}
    session.headers.update(
        {
            "Authorization": f"Bearer {ext.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Origin": endpoints.CHATGPT_BASE,
            "oai-device-id": ext.device_id,
        }
    )
    if ext.cookie_header:
        session.headers["Cookie"] = ext.cookie_header
    return session


def fresh_approval_sentinel(ext, session: Any) -> dict[str, str]:
    """Mint one checkout-approval Sentinel bound to this flow/session."""
    try:
        from ..sentinel import issue_sentinel_flow

        issued = issue_sentinel_flow(
            flow="checkout_session_approval",
            device_id=ext.device_id,
            session=session,
            proxy=ext.approve_proxy,
        )
        headers = {"OpenAI-Sentinel-Token": issued.token}
        if issued.so_token:
            headers["OpenAI-Sentinel-SO-Token"] = issued.so_token
        ext._log("sentinel", "checkout_session_approval Sentinel ready")
        return headers
    except Exception as exc:
        ext._log("sentinel", f"Sentinel unavailable: {_compact_diagnostic(exc)}")
        return {}


def set_stripe_proxy(ext, proxy: str) -> Any:
    normalized_proxy = _normalize_curl_proxy(normalize_proxy_url(proxy))
    stripe = getattr(ext, "_stripe_session", None)
    if stripe is None:
        stripe = ext._build_stage_session(normalized_proxy)
        ext._stripe_session = stripe
    elif hasattr(stripe, "proxies"):
        stripe.proxies = {"http": normalized_proxy, "https": normalized_proxy} if normalized_proxy else {}
    return stripe


def prepare_stage_proxy(ext, stage: str, proxy: str, attempt: int = 1) -> str:
    expected_country = ext.stage_proxy_countries.get(stage, "")
    prepared = normalize_proxy_url(proxy)
    if prepared and ext.rotate_proxy_sessions:
        prepared = rotate_stage_proxy_session(prepared, expected_country)
    label = redact_proxy_url(prepared)
    if not prepared:
        ext.proxy_exits[stage] = {"ok": True, "country_code": "", "ip": "", "proxy": "DIRECT"}
        return prepared
    if not ext.preflight_proxy_check:
        ext._log("proxy", f"{stage} attempt={attempt} proxy={label} (preflight disabled)")
        return prepared
    ext._log("proxy", f"{stage} attempt={attempt} checking expected={expected_country or 'ANY'} proxy={label}")
    result = probe_proxy(
        prepared,
        expected_country=expected_country,
        stage=stage,
        timeout=ext.proxy_probe_timeout,
    )
    ext.proxy_exits[stage] = {**result.to_dict(), "proxy": label}
    ext.proxy_state.record_result(stage, prepared, result.ok, result.error, result.country_code)
    if not result.ok:
        raise RuntimeError(
            f"proxy_preflight_failed:{stage}:expected={expected_country or 'ANY'}:"
            f"actual={result.country_code or 'unknown'}:{result.error}"
        )
    ext._log("proxy", f"{stage} exit={result.ip}/{result.country_code} {result.country}")
    return prepared


def record_stage_result(ext, stage: str, proxy: str, success: bool, reason: str = "") -> None:
    country = str((ext.proxy_exits.get(stage) or {}).get("country_code") or ext.stage_proxy_countries.get(stage) or "")
    ext.proxy_state.record_result(stage, proxy, success, reason, country)
