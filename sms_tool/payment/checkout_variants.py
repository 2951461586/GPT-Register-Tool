"""Checkout creation for the Codex-credit and redeem product lines.

:func:`~.protocol_pay.create_plan_checkout` owns subscription checkouts
(Plus/Go/Pro/Team). Two more product lines post to the same
``POST /backend-api/payments/checkout`` endpoint with a different ``entry_point``
and body shape, so they share its transport through
:func:`~.protocol_pay._create_checkout_session` instead of growing that
function's contract:

* **Codex credits** — ``codex_credit_purchase_modal`` + ``credit_purchase_data``
  (personalisation → usage → credits → add more). The result is a hosted
  ``cs_*`` checkout, so :func:`~.protocol_pay.execute_protocol_card_payment`
  pays it unchanged.
* **Redeem** — ``direct_purchase_redirect`` with an explicit empty
  ``promo_code``, which suppresses the account-level first-month-free promo so
  the checkout is a plain paid purchase of the chosen plan.

Both return the same session shape as :func:`~.protocol_pay.create_plan_checkout`
(``checkout_url`` / ``publishable_key`` / ``checkout_session_id`` / …).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .checkout_contract import (
    CHATGPT_BASE,
    CheckoutContractError,
    billing_currency_for,
    normalize_checkout_plan,
)
from .protocol_pay import ProtocolPaymentError, _create_checkout_session

#: The credit unit the checkout endpoint expects (``quantity`` is a credit count).
CREDIT_UNIT = "credit"
#: Quantity step the ChatGPT credit modal uses; a non-multiple is rejected server-side.
CREDIT_QUANTITY_STEP = 250


def build_credit_checkout_payload(
    *,
    quantity: int = 500,
    country: str = "US",
    currency: str = "",
    account_id: str = "",
    discount_offer_id: str = "",
    cancel_url: str = "",
) -> dict[str, Any]:
    """Build the ``codex_credit_purchase_modal`` payload."""
    try:
        qty = int(quantity or 0)
    except (TypeError, ValueError):
        qty = 0
    if qty <= 0 or qty % CREDIT_QUANTITY_STEP != 0:
        raise ProtocolPaymentError(
            f"credit quantity must be a positive multiple of {CREDIT_QUANTITY_STEP}",
            error_code="invalid_credit_quantity",
            error_stage="validation",
        )
    billing_country = str(country or "US").strip().upper()
    billing_currency = str(currency or billing_currency_for(billing_country)).strip().upper()
    credit_data: dict[str, Any] = {"quantity": qty, "unit": CREDIT_UNIT}
    if str(account_id or "").strip():
        credit_data["account_id"] = str(account_id).strip()
    if str(discount_offer_id or "").strip():
        credit_data["discount_offer_id"] = str(discount_offer_id).strip()
    return {
        "checkout_ui_mode": "custom",
        "entry_point": "codex_credit_purchase_modal",
        "credit_purchase_data": credit_data,
        "billing_details": {"country": billing_country, "currency": billing_currency},
        "cancel_url": str(cancel_url or "").strip() or f"{CHATGPT_BASE}/settings/usage",
    }


def build_redeem_checkout_payload(
    *,
    plan: str = "plus",
    country: str = "US",
    currency: str = "",
) -> dict[str, Any]:
    """Build the ``direct_purchase_redirect`` payload with an empty ``promo_code``."""
    try:
        _plan_key, plan_name = normalize_checkout_plan(plan)
    except CheckoutContractError as exc:
        raise ProtocolPaymentError(
            str(exc), error_code=exc.error_code, error_stage=exc.error_stage, retryable=exc.retryable
        ) from exc
    billing_country = str(country or "US").strip().upper()
    billing_currency = str(currency or billing_currency_for(billing_country)).strip().upper()
    return {
        "entry_point": "direct_purchase_redirect",
        "plan_name": plan_name,
        "billing_details": {
            "country": billing_country,
            "currency": billing_currency,
            "shouldUsePaidSubscriptionBillingCurrency": True,
        },
        "checkout_ui_mode": "custom",
        # Empty on purpose: an absent field lets the account-level promo apply.
        "promo_code": "",
    }


def _create_variant(
    payload: Mapping[str, Any],
    *,
    access_token: str,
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
    token = str(access_token or "").strip()
    if not token:
        raise ProtocolPaymentError(
            "ChatGPT checkout creation requires an access_token",
            error_code="missing_access_token",
            error_stage="validation",
        )
    billing_country = str((payload.get("billing_details") or {}).get("country") or "US")
    info = _create_checkout_session(
        payload,
        access_token=token,
        billing_country=billing_country,
        cookie_header=cookie_header,
        account_id=account_id,
        device_id=device_id,
        fingerprint_profile=fingerprint_profile,
        proxy=proxy,
        timeout=timeout,
        session=session,
        checkout_post_fn=checkout_post_fn,
        checkout_get_fn=checkout_get_fn,
    )
    return {"ok": True, "country": billing_country, **info}


def create_credit_checkout(
    *,
    quantity: int = 500,
    access_token: str,
    country: str = "US",
    currency: str = "",
    account_id: str = "",
    discount_offer_id: str = "",
    cancel_url: str = "",
    cookie_header: str = "",
    device_id: str = "",
    fingerprint_profile: str = "",
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    checkout_post_fn: Callable[..., Any] | None = None,
    checkout_get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Create a hosted checkout for ``quantity`` Codex credits."""
    payload = build_credit_checkout_payload(
        quantity=quantity,
        country=country,
        currency=currency,
        account_id=account_id,
        discount_offer_id=discount_offer_id,
        cancel_url=cancel_url,
    )
    return _create_variant(
        payload,
        access_token=access_token,
        cookie_header=cookie_header,
        account_id=account_id,
        device_id=device_id,
        fingerprint_profile=fingerprint_profile,
        proxy=proxy,
        timeout=timeout,
        session=session,
        checkout_post_fn=checkout_post_fn,
        checkout_get_fn=checkout_get_fn,
    )


def create_redeem_checkout(
    *,
    plan: str = "plus",
    access_token: str,
    country: str = "US",
    currency: str = "",
    account_id: str = "",
    cookie_header: str = "",
    device_id: str = "",
    fingerprint_profile: str = "",
    proxy: str = "",
    timeout: int = 30,
    session: Any | None = None,
    checkout_post_fn: Callable[..., Any] | None = None,
    checkout_get_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Create the paid (promo-free) checkout used by the redeem flow."""
    payload = build_redeem_checkout_payload(plan=plan, country=country, currency=currency)
    result = _create_variant(
        payload,
        access_token=access_token,
        cookie_header=cookie_header,
        account_id=account_id,
        device_id=device_id,
        fingerprint_profile=fingerprint_profile,
        proxy=proxy,
        timeout=timeout,
        session=session,
        checkout_post_fn=checkout_post_fn,
        checkout_get_fn=checkout_get_fn,
    )
    result["plan_name"] = str(payload["plan_name"])
    return result


__all__ = [
    "CREDIT_QUANTITY_STEP",
    "CREDIT_UNIT",
    "build_credit_checkout_payload",
    "build_redeem_checkout_payload",
    "create_credit_checkout",
    "create_redeem_checkout",
]
