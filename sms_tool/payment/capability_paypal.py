"""PayPal-specific capability probe (moved out of ``payment/capability.py``).

The probe is the only place in the payment capability dispatcher that needs the
PayPal Checkout extractor; keeping it in a sibling module keeps the
``payment -> paypal`` name dependency behind one payment-owned entry
(2026-12-20 deep scan D2).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .capability_results import (
    CapabilityProbeError,
    _safe_error,
    capability_probe_failure,
)
from .pp_link_helpers import stripe_amount_details


def paypal_probe_failure(exc: BaseException) -> dict[str, Any]:
    """Normalise a failed PayPal capability probe into the shared result shape.

    Extracted from the ``except`` handler so the handler itself stays free of
    boolean operators (``no-boolean-in-except`` scans the whole clause body).
    """
    return capability_probe_failure(
        "paypal",
        exc,
        default_error_code="paypal_capability_probe_failed",
    )


def paypal_capability_probe(
    *,
    access_token: str,
    auth_context: dict[str, Any],
    checkout_proxy: str,
    provider_proxy: str,
    stripe_init_proxy: str,
    payment_method_proxy: str,
    confirm_proxy: str,
    approve_proxy: str,
    promotion_proxy: str,
    target_country: str,
    checkout_country: str,
    promo_campaign_id: str,
    require_zero: bool,
    stage_proxy_countries: Mapping[str, str] | None,
    timeout: int,
) -> dict[str, Any]:
    """Probe PayPal capability on a disposable Checkout before side effects.

    The probe deliberately applies the promo to its own Checkout before
    Stripe init. The production flow remains standard Checkout -> confirm ->
    approve -> promo; this probe only answers whether the account can reach a
    zero-due PayPal offer without creating a payment method or approval.
    """
    try:
        from ..paypal.extract import PPLinkExtractor

        extractor = PPLinkExtractor(
            access_token=access_token,
            checkout_proxy=checkout_proxy,
            provider_proxy=provider_proxy,
            stripe_init_proxy=stripe_init_proxy,
            payment_method_proxy=payment_method_proxy,
            confirm_proxy=confirm_proxy,
            approve_proxy=approve_proxy,
            promotion_proxy=promotion_proxy,
            target_country=str(target_country or "US").upper(),
            checkout_country=str(checkout_country or target_country or "US").upper(),
            require_zero=bool(require_zero),
            promo_campaign_id=promo_campaign_id,
            stage_proxy_countries=dict(stage_proxy_countries or {}),
            max_stage_retries=1,
            max_checkout_retries=1,
            proxy_state=None,
            cookie_header=str(auth_context.get("cookie_header") or ""),
            device_id=str(auth_context.get("oai_did") or auth_context.get("device_id") or ""),
        )
        try:
            checkout = extractor._create_checkout()
        except Exception as exc:
            raise CapabilityProbeError(
                _safe_error(exc),
                error_code="checkout_transport_failed",
                error_stage="checkout_create",
                retryable=True,
                status="unknown",
            ) from exc
        cs_id = str(checkout.get("cs_id") or "")
        entity = str(checkout.get("processor_entity") or "")
        if cs_id.startswith("oaics_"):
            return {
                "ok": True,
                "operation": "payment_method_capability_probe",
                "payment_method": "paypal",
                "status": "completed",
                "classification": "eligible",
                "decision": "paypal_capability_available",
                "eligible": True,
                "method_available": True,
                "conclusive": True,
                "checkout_country": extractor.checkout_country,
                "checkout_session_present": True,
                "probe_checkout_kind": "oaics",
                "retryable": False,
            }
        if not extractor.enable_promotion or not extractor.checkout_update_promotion(cs_id, entity):
            return {
                "ok": True,
                "operation": "payment_method_capability_probe",
                "payment_method": "paypal",
                "status": "completed",
                "classification": "ineligible",
                "decision": "promotion_unavailable",
                "eligible": False,
                "method_available": True,
                "conclusive": True,
                "checkout_country": extractor.checkout_country,
                "checkout_session_present": True,
                "probe_checkout_kind": "stripe",
                "retryable": False,
            }
        try:
            init = extractor._stripe_init(cs_id, enforce_zero=True)
        except Exception as exc:
            raise CapabilityProbeError(
                _safe_error(exc),
                error_code="stripe_init_transport_failed",
                error_stage="stripe_init",
                retryable=True,
                status="unknown",
            ) from exc
        methods = [str(item).lower() for item in (init.get("payment_method_types") or [])]
        if methods and "paypal" not in methods:
            return {
                "ok": True,
                "operation": "payment_method_capability_probe",
                "payment_method": "paypal",
                "status": "completed",
                "classification": "ineligible",
                "decision": "payment_method_unavailable",
                "eligible": False,
                "method_available": False,
                "conclusive": True,
                "payment_method_types": methods,
                "checkout_country": extractor.checkout_country,
                "checkout_session_present": True,
                "probe_checkout_kind": "stripe",
                "retryable": False,
            }
        amount_info = _amount_from_init(init)
        return {
            "ok": True,
            "operation": "payment_method_capability_probe",
            "payment_method": "paypal",
            "status": "completed",
            "classification": "eligible",
            "decision": "paypal_zero_due_available",
            "eligible": True,
            "method_available": True,
            "conclusive": True,
            "amount": amount_info.get("amount"),
            "currency": amount_info.get("currency") or extractor.checkout_currency,
            "payment_method_types": methods,
            "checkout_country": extractor.checkout_country,
            "checkout_session_present": True,
            "probe_checkout_kind": "stripe",
            "retryable": False,
        }
    except Exception as exc:
        return paypal_probe_failure(exc)


def _amount_from_init(init: Mapping[str, Any]) -> dict[str, Any]:
    return stripe_amount_details(dict(init or {}))
