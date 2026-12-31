"""Non-CAPTCHA Stripe Hosted & ChatGPT Custom Checkout HTTP protocol entrypoints.

Split into cohesive sibling modules under ``sms_tool/payment/``:

* :mod:`.protocol_pay_common` — constants, :class:`ProtocolPaymentError`, card loading, pure helpers.
* :mod:`.protocol_pay_hosted` — :class:`HostedCheckoutProtocolClient` (Stripe ``cs_...``).
* :mod:`.protocol_pay_custom` — :class:`CustomCheckoutProtocolClient` (ChatGPT ``oaics_...``).

All public and helper names stay re-exported here for call-site and test compatibility.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..operation_journal import PaymentOperationConflict, PaymentOperationStore, conflict_result
from .checkout_contract import (
    CHATGPT_CHECKOUT_API,
    CHATGPT_STRIPE_CLIENT_BOOTSTRAP,
    CHECKOUT_PATH,
    CheckoutContractError,
    CheckoutSessionContract,
    build_plan_checkout_payload,
    chatgpt_checkout_page,
    normalize_checkout_plan,
    openai_pay_page,
)
from .protocol_codec import (
    billing_currency_for,
    openai_internal_checkout_id,
    processor_from_checkout_url,
    stripe_checkout_id,
)
from .protocol_pay_common import (
    CUSTOM_PAYMENT_UA as CUSTOM_PAYMENT_UA,
    CUSTOM_STRIPE_API_VERSION as CUSTOM_STRIPE_API_VERSION,
    HOSTED_API_VERSION as HOSTED_API_VERSION,
    HOSTED_ELEMENTS_VERSION as HOSTED_ELEMENTS_VERSION,
    HOSTED_PAYMENT_UA as HOSTED_PAYMENT_UA,
    ProtocolPaymentError as ProtocolPaymentError,
    _billing_email as _billing_email,
    _custom_outcome as _custom_outcome,
    _hosted_stage as _hosted_stage,
    _local_device_ids as _local_device_ids,
    _new_device_id as _new_device_id,
    _obj_id as _obj_id,
    _resolve_billing as _resolve_billing,
    _safe_json as _safe_json,
    _stripe_error_fields as _stripe_error_fields,
    _stripe_error_from_intent as _stripe_error_from_intent,
    load_card_from_env_or_file as load_card_from_env_or_file,
)
from .protocol_pay_custom import CustomCheckoutProtocolClient as CustomCheckoutProtocolClient
from .protocol_pay_hosted import HostedCheckoutProtocolClient as HostedCheckoutProtocolClient
from .pp_link_helpers import DEFAULT_STRIPE_PK as DEFAULT_STRIPE_PK
from .wire import _checkout_get, _checkout_post


def _resolve_plan_checkout_url(body: Mapping[str, Any], session: CheckoutSessionContract) -> str:
    for key in ("url", "checkout_url", "stripe_hosted_url", "hosted_url"):
        val = body.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    if session.checkout_session_id.startswith("cs_"):
        return openai_pay_page(session.checkout_session_id)
    return chatgpt_checkout_page(session.processor_entity, session.checkout_session_id)


def _fetch_bootstrap_publishable_key(
    *,
    access_token: str,
    cookie_header: str,
    proxy: str,
    timeout: int,
    extra_headers: Mapping[str, str],
    get_fn: Callable[..., Any],
    session: Any | None = None,
    profile_name: str = "",
    device_id: str = "",
) -> str:
    try:
        hdrs = dict(extra_headers) if extra_headers else None
        if get_fn is _checkout_get:
            resp = get_fn(
                CHATGPT_STRIPE_CLIENT_BOOTSTRAP,
                access_token,
                cookie_header,
                proxy,
                timeout,
                hdrs,
                session=session,
                profile_name=profile_name,
                device_id=device_id,
            )
        else:
            resp = get_fn(CHATGPT_STRIPE_CLIENT_BOOTSTRAP, access_token, cookie_header, proxy, timeout, hdrs)
    except (OSError, RuntimeError, ValueError):
        return ""
    if int(getattr(resp, "status_code", 0) or 0) >= 400:
        return ""
    payload = _safe_json(resp)
    key = str(payload.get("publishable_key") or payload.get("stripe_publishable_key") or "").strip()
    return key if key.startswith("pk_") else ""


def _create_checkout_session(
    payload: Mapping[str, Any],
    *,
    access_token: str,
    billing_country: str,
    cookie_header: str = "",
    account_id: str = "",
    device_id: str = "",
    fingerprint_profile: str = "",
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    checkout_post_fn: Callable[..., Any] | None = None,
    checkout_get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """POST one ``/backend-api/payments/checkout`` payload and resolve its session.

    Shared by the subscription, Codex-credit and redeem checkout shapes: they
    differ only in the payload, so the transport, the contract parse and the
    publishable-key bootstrap live once.
    """
    token = str(access_token or "").strip()
    billing_country = str(payload["billing_details"]["country"])
    billing_currency = str(payload["billing_details"]["currency"])
    req_timeout = max(5, int(timeout or 30))
    headers: dict[str, str] = {
        "x-openai-target-path": CHECKOUT_PATH,
        "x-openai-target-route": CHECKOUT_PATH,
    }
    clean_account_id = str(account_id or "").strip()
    clean_device_id = str(device_id or "").strip()
    clean_fp = str(fingerprint_profile or "").strip()
    if clean_account_id:
        headers["Chatgpt-Account-Id"] = clean_account_id
    if clean_device_id:
        headers["OAI-Device-Id"] = clean_device_id

    poster = checkout_post_fn or _checkout_post
    getter = checkout_get_fn or _checkout_get
    try:
        if poster is _checkout_post:
            resp = poster(
                CHATGPT_CHECKOUT_API,
                payload,
                token,
                str(cookie_header or ""),
                str(proxy or ""),
                req_timeout,
                headers,
                session=session,
                profile_name=clean_fp,
                device_id=clean_device_id,
            )
        else:
            resp = poster(
                CHATGPT_CHECKOUT_API, payload, token, str(cookie_header or ""), str(proxy or ""), req_timeout, headers
            )
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProtocolPaymentError(
            f"checkout create transport failed ({type(exc).__name__})",
            error_code="checkout_create_transport_error",
            error_stage="checkout",
            retryable=True,
        ) from exc

    status = int(getattr(resp, "status_code", 0) or 0)
    body = _safe_json(resp)
    if status >= 400:
        detail = str(body.get("detail") or body.get("message") or _stripe_error_fields(body)["message"] or "")[:240]
        raise ProtocolPaymentError(
            detail or f"checkout create returned HTTP {status}",
            error_code=f"checkout_create_http_{status}",
            error_stage="checkout",
            retryable=status in {429, 500, 502, 503, 504},
            status_code=status,
        )
    try:
        contract = CheckoutSessionContract.from_payload(body, billing_country=billing_country)
    except CheckoutContractError as exc:
        raise ProtocolPaymentError(
            str(exc), error_code=exc.error_code, error_stage=exc.error_stage, retryable=exc.retryable
        ) from exc

    publishable_key = contract.publishable_key
    if not publishable_key:
        bootstrap_headers = {k: v for k, v in headers.items() if k in {"Chatgpt-Account-Id", "OAI-Device-Id"}}
        publishable_key = _fetch_bootstrap_publishable_key(
            access_token=token,
            cookie_header=str(cookie_header or ""),
            proxy=str(proxy or ""),
            timeout=req_timeout,
            extra_headers=bootstrap_headers,
            get_fn=getter,
            session=session,
            profile_name=clean_fp,
            device_id=clean_device_id,
        )
    checkout_url = _resolve_plan_checkout_url(body, contract)
    return {
        "checkout_session_id": contract.checkout_session_id,
        "processor_entity": contract.processor_entity,
        "publishable_key": publishable_key,
        "checkout_url": checkout_url,
        "customer_session_client_secret": str(body.get("customer_session_client_secret") or ""),
        "confirm_return_url": str(body.get("confirm_return_url") or body.get("return_url") or ""),
        "account_id": clean_account_id,
    }


def create_plan_checkout(
    *,
    plan: str = "plus",
    access_token: str,
    country: str = "US",
    currency: str = "",
    promo: bool = False,
    promo_campaign_id: str = "",
    promo_code: str = "",
    workspace_name: str = "",
    seat_quantity: int = 5,
    price_interval: str = "month",
    checkout_ui_mode: str = "",
    cookie_header: str = "",
    account_id: str = "",
    device_id: str = "",
    fingerprint_profile: str = "",
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    checkout_post_fn: Callable[..., Any] | None = None,
    checkout_get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Create a native ChatGPT checkout session for Plus, Go, Pro, Pro Lite, Pro Max, or Team."""
    token = str(access_token or "").strip()
    if not token:
        raise ProtocolPaymentError(
            "ChatGPT checkout creation requires an access_token",
            error_code="missing_access_token",
            error_stage="validation",
        )
    try:
        plan_key, _plan_name = normalize_checkout_plan(plan)
        payload = build_plan_checkout_payload(
            plan=plan_key,
            country=country,
            currency=currency,
            promo=promo,
            promo_campaign_id=promo_campaign_id,
            promo_code=promo_code,
            workspace_name=workspace_name,
            seat_quantity=seat_quantity,
            price_interval=price_interval,
            checkout_ui_mode=checkout_ui_mode,
        )
    except CheckoutContractError as exc:
        raise ProtocolPaymentError(
            str(exc), error_code=exc.error_code, error_stage=exc.error_stage, retryable=exc.retryable
        ) from exc

    billing_country = str(payload["billing_details"]["country"])
    billing_currency = str(payload["billing_details"]["currency"])
    session_info = _create_checkout_session(
        payload,
        access_token=token,
        billing_country=billing_country,
        cookie_header=str(cookie_header or ""),
        account_id=str(account_id or ""),
        device_id=str(device_id or ""),
        fingerprint_profile=str(fingerprint_profile or ""),
        proxy=str(proxy or ""),
        timeout=timeout,
        session=session,
        checkout_post_fn=checkout_post_fn,
        checkout_get_fn=checkout_get_fn,
    )
    return {
        "ok": True,
        "plan": plan_key,
        "plan_name": str(payload["plan_name"]),
        "country": billing_country,
        "currency": billing_currency,
        "checkout_ui_mode": str(payload["checkout_ui_mode"]),
        **session_info,
    }


def quote_team_hosted_checkout(
    checkout_url: str,
    *,
    publishable_key: str,
    country: str = "US",
    currency: str = "",
    billing: Mapping[str, str] | None = None,
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    device_id: str = "",
    fingerprint_profile: str = "",
) -> dict[str, Any]:
    """Read-only quote helper for a Stripe Hosted Checkout (``cs_...``) URL/ID."""
    client = HostedCheckoutProtocolClient(
        proxy=proxy,
        timeout=timeout,
        session=session,
        device_id=device_id,
        fingerprint_profile=fingerprint_profile,
    )
    resolved_billing = _resolve_billing(billing, country=country) if (billing or country) else None
    resolved_currency = str(currency or billing_currency_for(country or "US")).upper()
    try:
        return client.quote(
            session_id=checkout_url,
            publishable_key=publishable_key,
            billing=resolved_billing,
            currency=resolved_currency,
        )
    finally:
        client.close()


def pay_team_hosted_checkout(
    checkout_url: str,
    *,
    publishable_key: str,
    card: Mapping[str, Any] | None = None,
    payment_method_id: str = "",
    country: str = "US",
    currency: str = "",
    billing: Mapping[str, str] | None = None,
    proxy: str = "",
    timeout: int = 30,
    max_poll_tries: int = 10,
    poll_interval_seconds: float = 1.0,
    fetch_timing: bool = True,
    session: Any | None = None,
    device_id: str = "",
    fingerprint_profile: str = "",
    on_confirm_start: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Execute a non-CAPTCHA Stripe Hosted Checkout card payment."""
    client = HostedCheckoutProtocolClient(
        proxy=proxy,
        timeout=timeout,
        session=session,
        device_id=device_id,
        fingerprint_profile=fingerprint_profile,
    )
    try:
        return client.pay(
            checkout_url,
            publishable_key=publishable_key,
            card=card,
            payment_method_id=payment_method_id,
            billing=billing,
            country=country,
            currency=currency,
            max_poll_tries=max_poll_tries,
            poll_interval_seconds=poll_interval_seconds,
            fetch_timing=fetch_timing,
            on_confirm_start=on_confirm_start,
        )
    finally:
        client.close()


def pay_custom_checkout(
    checkout_url: str,
    *,
    access_token: str,
    publishable_key: str,
    amount_minor: int = 0,
    currency: str = "USD",
    country: str = "US",
    card: Mapping[str, Any] | None = None,
    billing: Mapping[str, str] | None = None,
    cookie_header: str = "",
    account_id: str = "",
    device_id: str = "",
    fingerprint_profile: str = "",
    proxy: str = "",
    timeout: int = 30,
    read_only: bool = False,
    expected_amount_minor: int | None = None,
    context: dict[str, Any] | None = None,
    max_poll_tries: int = 5,
    poll_interval_seconds: float = 1.0,
    sleep_fn: Callable[[float], None] | None = None,
    on_confirm_start: Callable[[], None] | None = None,
    auto_3ds: bool = False,
) -> dict[str, Any]:
    """Execute or inspect a non-CAPTCHA ChatGPT ``oaics_`` Custom Checkout payment."""
    client = CustomCheckoutProtocolClient(
        access_token=access_token,
        cookie_header=cookie_header,
        proxy=proxy,
        timeout=timeout,
        account_id=account_id,
        device_id=device_id,
        fingerprint_profile=fingerprint_profile,
        sleep_fn=sleep_fn,
        max_poll_tries=max_poll_tries,
        poll_interval_seconds=poll_interval_seconds,
        on_confirm_start=on_confirm_start,
        auto_3ds=auto_3ds,
    )
    run_ctx = context if context is not None else {}
    resolved_country = str((billing or {}).get("country") or country or "US").strip().upper() or "US"
    spec = {
        "checkout_url": checkout_url,
        "checkout_id": openai_internal_checkout_id(checkout_url),
        "publishable_key": publishable_key,
        "currency": str(currency or billing_currency_for(resolved_country)).upper(),
        "country": resolved_country,
        "amount_minor": int(amount_minor),
        "expected_amount_minor": expected_amount_minor,
        "processor": processor_from_checkout_url(checkout_url) or "openai_llc",
    }
    try:
        return client.run(run_ctx, spec, card=card, billing=billing, read_only=read_only)
    finally:
        client.close()


def _journal_finish_payload(result: Mapping[str, Any], *, mode: str) -> dict[str, Any]:
    state = str(result.get("state") or "").strip().lower()
    if state == "paid" or result.get("ok") is True:
        return {
            "ok": True,
            "status": "completed",
            "payment_method": mode,
            "operation": "protocol_card_pay",
            "side_effect_started": True,
            "requires_reconciliation": False,
            "retryable": False,
        }
    if state in {"unknown", "pending"} or result.get("requires_reconciliation") is True:
        return {
            "ok": False,
            "status": "unknown",
            "payment_method": mode,
            "operation": "protocol_card_pay",
            "error": str(result.get("message") or result.get("error") or "payment outcome unknown"),
            "error_code": str(result.get("code") or result.get("error_code") or "payment_outcome_unknown"),
            "error_stage": str(result.get("stage") or result.get("error_stage") or "confirm"),
            "side_effect_started": True,
            "requires_reconciliation": True,
            "retryable": False,
        }
    return {
        "ok": False,
        "status": "failed",
        "payment_method": mode,
        "operation": "protocol_card_pay",
        "error": str(result.get("message") or result.get("error") or "protocol card payment failed"),
        "error_code": str(result.get("code") or result.get("error_code") or state or "card_payment_failed"),
        "error_stage": str(result.get("stage") or result.get("error_stage") or "payment"),
        "side_effect_started": False,
        "requires_reconciliation": False,
        "retryable": True,
    }


def _run_with_operation_journal(
    session_id: str,
    *,
    mode: str,
    checkout_url: str,
    runtime_config: Mapping[str, Any] | None,
    operation_id: str,
    idempotency_key: str,
    runner: Callable[[Callable[[], None]], dict[str, Any]],
) -> dict[str, Any]:
    if runtime_config is None and not idempotency_key:
        return runner(lambda: None)
    key = str(idempotency_key or f"protocol_card_pay:{session_id}").strip()
    try:
        op = PaymentOperationStore.from_config(runtime_config or {}).begin(
            payment_method=mode,
            operation="protocol_card_pay",
            idempotency_key=key,
            operation_id=operation_id,
        )
    except PaymentOperationConflict as exc:
        conflict = conflict_result(exc)
        return {
            **conflict,
            "mode": mode,
            "session_id": session_id,
            "checkout_url": checkout_url,
            "state": "unknown" if conflict.get("requires_reconciliation") else "failed",
            "message": str(conflict.get("error") or "payment operation replay blocked"),
        }

    confirm_started = False
    finished = False

    def mark_confirm_started() -> None:
        nonlocal confirm_started
        confirm_started = True
        op.checkpoint("confirm", "running", side_effect_started=True)

    try:
        result = runner(mark_confirm_started)
        op.finish(_journal_finish_payload(result, mode=mode))
        finished = True
        return {
            **result,
            "operation_id": op.operation_id,
            "idempotency_key_hash": op.idempotency_key_hash,
        }
    finally:
        if not finished:
            if confirm_started:
                op.fail_unknown("confirm", "protocol_card_pay_aborted")
            else:
                op.finish(
                    {
                        "ok": False,
                        "status": "failed",
                        "payment_method": mode,
                        "operation": "protocol_card_pay",
                        "error": "protocol card payment aborted before confirm",
                        "error_code": "protocol_card_pay_aborted",
                        "error_stage": "setup",
                        "side_effect_started": False,
                        "requires_reconciliation": False,
                        "retryable": True,
                    }
                )


def execute_protocol_card_payment(
    checkout_url: str,
    *,
    publishable_key: str,
    card: Mapping[str, Any] | None = None,
    payment_method_id: str = "",
    access_token: str = "",
    cookie_header: str = "",
    account_id: str = "",
    device_id: str = "",
    fingerprint_profile: str = "",
    country: str = "US",
    currency: str = "",
    billing: Mapping[str, str] | None = None,
    proxy: str = "",
    timeout: int = 30,
    read_only: bool = False,
    quote_only: bool = False,
    runtime_config: Mapping[str, Any] | None = None,
    operation_id: str = "",
    idempotency_key: str = "",
    auto_3ds: bool = False,
    expected_amount_minor: int | None = None,
) -> dict[str, Any]:
    """Auto-route a Stripe Hosted (``cs_``) or ChatGPT Custom (``oaics_``) checkout."""
    # One owner for the default publishable key: an empty value means "use the
    # shared Stripe key" (``PP_STRIPE_PUBLISHABLE_KEY`` overrides it).
    publishable_key = str(publishable_key or "").strip() or DEFAULT_STRIPE_PK
    cs_id = stripe_checkout_id(checkout_url)
    if cs_id:
        if quote_only or read_only:
            return quote_team_hosted_checkout(
                checkout_url,
                publishable_key=publishable_key,
                country=country,
                currency=currency,
                billing=billing,
                proxy=proxy,
                timeout=timeout,
                device_id=device_id,
                fingerprint_profile=fingerprint_profile,
            )
        return _run_with_operation_journal(
            cs_id,
            mode="hosted_checkout",
            checkout_url=checkout_url,
            runtime_config=runtime_config,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            runner=lambda on_confirm: pay_team_hosted_checkout(
                checkout_url,
                publishable_key=publishable_key,
                card=card,
                payment_method_id=payment_method_id,
                country=country,
                currency=currency,
                billing=billing,
                proxy=proxy,
                timeout=timeout,
                device_id=device_id,
                fingerprint_profile=fingerprint_profile,
                on_confirm_start=on_confirm,
            ),
        )
    oaics_id = openai_internal_checkout_id(checkout_url)
    if oaics_id:
        if not access_token:
            raise ProtocolPaymentError(
                "ChatGPT oaics_ custom checkout requires an access_token",
                error_code="missing_access_token",
                error_stage="validation",
            )
        is_ro = read_only or quote_only
        if not is_ro and str(payment_method_id or "").strip() and card is None:
            raise ProtocolPaymentError(
                "ChatGPT oaics_ custom checkout uses Stripe confirmation tokens and does not accept an existing pm_ payment_method_id",
                error_code="oaics_payment_method_id_unsupported",
                error_stage="validation",
            )
        if is_ro:
            return pay_custom_checkout(
                checkout_url,
                access_token=access_token,
                publishable_key=publishable_key,
                country=country,
                currency=currency or billing_currency_for(country),
                card=card,
                billing=billing,
                cookie_header=cookie_header,
                account_id=account_id,
                device_id=device_id,
                fingerprint_profile=fingerprint_profile,
                proxy=proxy,
                timeout=timeout,
                read_only=True,
                auto_3ds=auto_3ds,
                expected_amount_minor=expected_amount_minor,
            )
        return _run_with_operation_journal(
            oaics_id,
            mode="custom_checkout",
            checkout_url=checkout_url,
            runtime_config=runtime_config,
            operation_id=operation_id,
            idempotency_key=idempotency_key,
            runner=lambda on_confirm: pay_custom_checkout(
                checkout_url,
                access_token=access_token,
                publishable_key=publishable_key,
                country=country,
                currency=currency or billing_currency_for(country),
                card=card,
                billing=billing,
                cookie_header=cookie_header,
                account_id=account_id,
                device_id=device_id,
                fingerprint_profile=fingerprint_profile,
                proxy=proxy,
                timeout=timeout,
                read_only=False,
                on_confirm_start=on_confirm,
                auto_3ds=auto_3ds,
                expected_amount_minor=expected_amount_minor,
            ),
        )
    raise ProtocolPaymentError(
        "checkout_url must contain either a Stripe cs_ or ChatGPT oaics_ session id",
        error_code="unsupported_checkout_url",
        error_stage="validation",
    )


__all__ = [
    "CUSTOM_PAYMENT_UA",
    "CUSTOM_STRIPE_API_VERSION",
    "CustomCheckoutProtocolClient",
    "HOSTED_API_VERSION",
    "HOSTED_ELEMENTS_VERSION",
    "HOSTED_PAYMENT_UA",
    "HostedCheckoutProtocolClient",
    "ProtocolPaymentError",
    "create_plan_checkout",
    "execute_protocol_card_payment",
    "load_card_from_env_or_file",
    "pay_custom_checkout",
    "pay_team_hosted_checkout",
    "quote_team_hosted_checkout",
]
