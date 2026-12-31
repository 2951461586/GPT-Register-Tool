"""Subscription upgrade (proration) protocol — Plus/Go → Pro/Pro Max.

The checkout path (:mod:`.protocol_pay`) creates a *new* subscription. An account
that is already subscribed changes plan through a different endpoint family:

1. ``GET  /backend-api/subscriptions?account_id=…`` — current plan,
2. ``GET  /backend-api/subscriptions/update/preview?account_id=…&updated_plan=…``
   — the proration preview, and the **0-cost hard stop**: :func:`preview_upgrade`
   never mutates anything,
3. ``POST /backend-api/subscriptions/update`` ``{account_id, updated_plan,
   flow_id, mutation_attempt_id[, payment_method_id]}`` — charges the default
   card the prorated difference; ``requires_action`` means a 3DS challenge,
4. ``GET  /backend-api/subscriptions`` — poll until the plan matches.

Only :func:`submit_upgrade` with ``confirm=True`` reaches step 3.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from typing import Any

from .checkout_contract import (
    CHATGPT_SUBSCRIPTION_UPDATE,
    CHATGPT_SUBSCRIPTION_UPDATE_PREVIEW,
    CHATGPT_SUBSCRIPTIONS,
    CheckoutContractError,
    normalize_checkout_plan,
)
from .protocol_pay import ProtocolPaymentError, _safe_json
from .wire import _checkout_get, _checkout_post


def _plan_name(plan: Any) -> str:
    try:
        _key, api_name = normalize_checkout_plan(plan)
    except CheckoutContractError as exc:
        raise ProtocolPaymentError(
            str(exc), error_code=exc.error_code, error_stage=exc.error_stage, retryable=exc.retryable
        ) from exc
    return api_name


def _route_headers(path: str, *, account_id: str, device_id: str = "") -> dict[str, str]:
    headers = {"x-openai-target-path": path, "x-openai-target-route": path}
    if account_id:
        headers["Chatgpt-Account-Id"] = account_id
    if device_id:
        headers["OAI-Device-Id"] = device_id
    return headers


def _get_json(
    url: str,
    path: str,
    *,
    access_token: str,
    cookie_header: str,
    proxy: str,
    timeout: int,
    account_id: str,
    device_id: str,
    session: Any,
    get_fn: Callable[..., Any] | None,
) -> tuple[int, dict[str, Any]]:
    headers = _route_headers(path, account_id=account_id, device_id=device_id)
    caller = get_fn or _checkout_get
    try:
        if get_fn is None:
            resp = caller(url, access_token, cookie_header, proxy, timeout, headers, session=session)
        else:
            resp = caller(url, access_token, cookie_header, proxy, timeout, headers)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProtocolPaymentError(
            f"subscription read transport failed ({type(exc).__name__})",
            error_code="subscription_transport_error",
            error_stage="subscription",
            retryable=True,
        ) from exc
    status = int(getattr(resp, "status_code", 0) or 0)
    return status, _safe_json(resp)


def _post_json(
    url: str,
    path: str,
    body: Mapping[str, Any],
    *,
    access_token: str,
    cookie_header: str,
    proxy: str,
    timeout: int,
    account_id: str,
    device_id: str,
    session: Any,
    post_fn: Callable[..., Any] | None,
) -> tuple[int, dict[str, Any]]:
    headers = _route_headers(path, account_id=account_id, device_id=device_id)
    caller = post_fn or _checkout_post
    try:
        if post_fn is None:
            resp = caller(url, dict(body), access_token, cookie_header, proxy, timeout, headers, session=session)
        else:
            resp = caller(url, dict(body), access_token, cookie_header, proxy, timeout, headers)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProtocolPaymentError(
            f"subscription write transport failed ({type(exc).__name__})",
            error_code="subscription_transport_error",
            error_stage="subscription",
            retryable=True,
        ) from exc
    status = int(getattr(resp, "status_code", 0) or 0)
    return status, _safe_json(resp)


def fetch_subscription(
    *,
    access_token: str,
    account_id: str = "",
    cookie_header: str = "",
    device_id: str = "",
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Current subscription state (``plan_type`` / ``will_renew`` / …)."""
    url = f"{CHATGPT_SUBSCRIPTIONS}?account_id={account_id}" if account_id else CHATGPT_SUBSCRIPTIONS
    status, payload = _get_json(
        url,
        "/backend-api/subscriptions",
        access_token=access_token,
        cookie_header=cookie_header,
        proxy=proxy,
        timeout=timeout,
        account_id=account_id,
        device_id=device_id,
        session=session,
        get_fn=get_fn,
    )
    if status >= 400:
        raise ProtocolPaymentError(
            str(payload.get("detail") or payload.get("message") or f"subscriptions HTTP {status}")[:240],
            error_code=f"subscription_http_{status}",
            error_stage="subscription",
            retryable=status in {429, 500, 502, 503, 504},
            status_code=status,
        )
    raw_ent = payload.get("entitlement")
    entitlement: Mapping[str, Any] = raw_ent if isinstance(raw_ent, Mapping) else {}
    return {
        "ok": True,
        "plan_type": str(payload.get("plan_type") or entitlement.get("subscription_plan") or "").lower(),
        "will_renew": payload.get("will_renew"),
        "is_active": payload.get("is_active"),
        "raw_keys": sorted(str(key) for key in payload),
    }


def preview_upgrade(
    *,
    plan: str,
    access_token: str,
    account_id: str = "",
    cookie_header: str = "",
    device_id: str = "",
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """The 0-cost proration preview for moving to ``plan`` (never mutates)."""
    plan_name = _plan_name(plan)
    query = f"updated_plan={plan_name}" + (f"&account_id={account_id}" if account_id else "")
    path = "/backend-api/subscriptions/update/preview"
    status, payload = _get_json(
        f"{CHATGPT_SUBSCRIPTION_UPDATE_PREVIEW}?{query}",
        path,
        access_token=access_token,
        cookie_header=cookie_header,
        proxy=proxy,
        timeout=timeout,
        account_id=account_id,
        device_id=device_id,
        session=session,
        get_fn=get_fn,
    )
    if status >= 400:
        raise ProtocolPaymentError(
            str(payload.get("detail") or payload.get("message") or f"upgrade preview HTTP {status}")[:240],
            error_code=f"upgrade_preview_http_{status}",
            error_stage="preview",
            retryable=status in {429, 500, 502, 503, 504},
            status_code=status,
        )
    preview_payload: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    return {
        "ok": True,
        "state": "preview",
        "plan_name": plan_name,
        "preview": preview_payload,
        "amount_due": preview_payload.get("amount_due"),
        "currency": str(preview_payload.get("currency") or ""),
    }


def submit_upgrade(
    *,
    plan: str,
    access_token: str,
    confirm: bool = False,
    account_id: str = "",
    payment_method_id: str = "",
    cookie_header: str = "",
    device_id: str = "",
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    get_fn: Callable[..., Any] | None = None,
    post_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Upgrade the subscription, or only preview it when ``confirm`` is false.

    ``confirm=False`` is the default on purpose: a caller that forgets the flag
    gets the 0-cost preview instead of a charge. The submitted body carries a
    fresh ``flow_id`` and ``mutation_attempt_id`` so a retry is a new mutation
    rather than a replay of the first one.
    """
    plan_name = _plan_name(plan)
    if not confirm:
        preview = preview_upgrade(
            plan=plan,
            access_token=access_token,
            account_id=account_id,
            cookie_header=cookie_header,
            device_id=device_id,
            proxy=proxy,
            timeout=timeout,
            session=session,
            get_fn=get_fn,
        )
        return {**preview, "state": "preview", "confirmed": False}
    body: dict[str, Any] = {
        "updated_plan": plan_name,
        "flow_id": str(uuid.uuid4()),
        "mutation_attempt_id": str(uuid.uuid4()),
    }
    if account_id:
        body["account_id"] = account_id
    if payment_method_id:
        body["payment_method_id"] = payment_method_id
    status, payload = _post_json(
        CHATGPT_SUBSCRIPTION_UPDATE,
        "/backend-api/subscriptions/update",
        body,
        access_token=access_token,
        cookie_header=cookie_header,
        proxy=proxy,
        timeout=timeout,
        account_id=account_id,
        device_id=device_id,
        session=session,
        post_fn=post_fn,
    )
    if status >= 400:
        detail = str(payload.get("detail") or payload.get("message") or f"upgrade HTTP {status}")[:240]
        return {
            "ok": False,
            "state": "requires_action" if status == 402 else "failed",
            "plan_name": plan_name,
            "error": detail,
            "error_code": f"upgrade_http_{status}",
            "retryable": status in {429, 500, 502, 503, 504},
            "status_code": status,
        }
    return {
        "ok": True,
        "state": "submitted",
        "confirmed": True,
        "plan_name": plan_name,
        "subscription": payload,
        "flow_id": body["flow_id"],
    }


__all__ = ["fetch_subscription", "preview_upgrade", "submit_upgrade"]
