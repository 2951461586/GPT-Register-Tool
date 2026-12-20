"""PayPal PPLinkExtractor stage functions (split out of ``paypal/extract.py``)."""

from __future__ import annotations

from ..payment.wire import PayPalHttpError
from ..payment.wire import _checkout_post
import json

from ..kernel.timeouts import CHATGPT_TIMEOUT
from ..payment.pp_link_helpers import (
    billing_for_country,
    reserve_billing_variant,
)

from ..payment.checkout_contract import (
    CheckoutRequestContract,
    CheckoutSessionContract,
    browser_profile_for_country,
)

from .proxy import (
    is_retryable_network_error,
    redact_proxy_url,
)

from ..transport import endpoints


def checkout_contract(ext) -> CheckoutRequestContract:
    """Build the canonical checkout contract for this run.

    Locale and timezone follow the checkout egress country so the Stripe
    fingerprint matches where the session is actually created.
    """
    browser = browser_profile_for_country(ext.checkout_country)
    return CheckoutRequestContract.for_payment_method(
        "paypal",
        billing_country=ext.checkout_country,
        currency=ext.checkout_currency,
        browser_locale=browser.browser_locale,
        browser_timezone=browser.browser_timezone,
        promo_campaign_id=ext.promo_campaign_id,
    )


def create_checkout(ext) -> dict:
    base_proxy = ext.checkout_proxy
    ext._log(
        "checkout",
        f"Stage 1: proxy={redact_proxy_url(base_proxy)} billing={ext.checkout_country}/{ext.checkout_currency} target={ext.target_country}",
    )
    body = ext._checkout_contract().checkout_payload()
    for attempt in range(1, ext.max_stage_retries + 1):
        attempt_proxy = base_proxy
        try:
            attempt_proxy = ext._prepare_stage_proxy("checkout", base_proxy, attempt)
            # The device id must match the ``chatgpt_checkout`` Sentinel pair
            # minted for this create request, so present it explicitly rather
            # than relying on the account cookie carrying ``oai-did``.
            r = _checkout_post(
                endpoints.CHATGPT_CHECKOUT_API,
                body,
                ext.access_token,
                ext.cookie_header,
                attempt_proxy,
                CHATGPT_TIMEOUT,
                extra_headers={"OAI-Device-Id": ext.device_id} if ext.device_id else None,
            )
            if r.status_code >= 400:
                raise PayPalHttpError(
                    "checkout",
                    endpoints.CHATGPT_CHECKOUT_API,
                    r,
                    retryable=r.status_code in {408, 425, 429} or r.status_code >= 500,
                )
            data = r.json()
            session = CheckoutSessionContract.from_payload(
                data,
                billing_country=ext.checkout_country,
                fallback_publishable_key=ext.stripe_pk,
            )
            cs_id = session.checkout_session_id
            processor_entity = session.processor_entity
            pk = session.publishable_key
            if pk.startswith("pk_"):
                ext.stripe_pk = pk
            else:
                ext._log(
                    "checkout",
                    "checkout 未返回 publishable_key，回退到默认 PK（若失效请设置 PP_STRIPE_PUBLISHABLE_KEY）",
                )
            ext.checkout_proxy = attempt_proxy
            ext._record_stage_result("checkout", attempt_proxy, True)
            ext._log("checkout", f"checkout 成功: cs_id={cs_id}")
            return {
                "cs_id": cs_id,
                "processor_entity": processor_entity,
                "stripe_publishable_key": ext.stripe_pk,
                "billing_country": ext.checkout_country,
                "currency": ext.checkout_currency,
            }
        except Exception as e:
            ext._record_stage_result("checkout", attempt_proxy, False, str(e))
            ext._log("checkout", f"checkout 第 {attempt} 次失败: {e}")
            retryable = is_retryable_network_error(e) or "proxy_preflight_failed" in str(e)
            if attempt < ext.max_stage_retries and retryable:
                ext._log("checkout", f"retry {attempt + 1}/{ext.max_stage_retries} with a new proxy session")
            else:
                raise
    # Only reachable when ``max_stage_retries`` is <= 0: no attempt ran.
    raise RuntimeError("checkout: max_stage_retries must be at least 1")


def checkout_page_url(ext, cs_id: str, processor_entity: str) -> str:
    entity = processor_entity or ("openai_llc" if ext.checkout_country == "US" else "openai_ie")
    return endpoints.chatgpt_checkout_page(entity, cs_id)


def checkout_update_promotion(ext, cs_id: str, processor_entity: str) -> bool:
    """Apply the 0-due promo to an existing checkout via /checkout/update.

    Routed through ``promotion_proxy`` (a promo-eligible region egress).
    Returns True on success. Non-fatal on failure: logs and returns False so
    the downstream ``require_zero`` gate in _stripe_init decides the outcome.
    """
    ext._log("promotion", f"Stage 1.5: proxy={redact_proxy_url(ext.promotion_proxy)} promo={ext.promo_campaign_id}")
    body = {
        "checkout_session_id": cs_id,
        "processor_entity": processor_entity,
        "plan_name": "chatgptplusplan",
        "price_interval": "month",
        "seat_quantity": 1,
        "promo_campaign": {
            "promo_campaign_id": ext.promo_campaign_id,
            "is_coupon_from_query_param": False,
        },
    }
    extra_headers = {
        "Referer": ext._checkout_page_url(cs_id, processor_entity),
        "x-openai-target-path": "/backend-api/payments/checkout/update",
        "x-openai-target-route": "/backend-api/payments/checkout/update",
    }
    try:
        ext.promotion_proxy = ext._prepare_stage_proxy("promotion", ext.promotion_proxy)
        r = _checkout_post(
            endpoints.CHATGPT_CHECKOUT_UPDATE,
            body,
            ext.access_token,
            ext.cookie_header,
            ext.promotion_proxy,
            CHATGPT_TIMEOUT,
            extra_headers=extra_headers,
        )
    except Exception as e:
        ext._record_stage_result("promotion", ext.promotion_proxy, False, str(e))
        ext._log("promotion", f"checkout/update 请求异常 (忽略, 由 require_zero 兜底): {e}")
        return False
    if r.status_code >= 400:
        ext._record_stage_result("promotion", ext.promotion_proxy, False, f"HTTP {r.status_code}")
        ext._log("promotion", f"checkout/update 失败 {r.status_code}: {r.text[:200]} (忽略, 由 require_zero 兜底)")
        return False
    try:
        payload = r.json() or {}
    except Exception:
        payload = {}
    if isinstance(payload, dict) and payload.get("success") is False:
        ext._record_stage_result("promotion", ext.promotion_proxy, False, "promotion_rejected")
        ext._log("promotion", f"checkout/update 被拒: {json.dumps(payload, ensure_ascii=False)[:200]}")
        return False
    ext._record_stage_result("promotion", ext.promotion_proxy, True)
    ext._log("promotion", "checkout/update 成功: 促销已应用到当前 checkout")
    return True


def billing_identity(ext) -> dict:
    """Billing identity for this run, with the variant resolved once.

    ``_checkout_update_taxes`` and ``_create_payment_method`` are two stages
    of the *same* Checkout, so they must bill from the same address: a
    rotating default in ``billing_for_country`` would let the tax sync and
    the payment method disagree. The variant is therefore reserved on first
    use and cached on the instance. The email stays per-call, as before.
    """
    if ext._billing_variant is None:
        ext._billing_variant = reserve_billing_variant(ext.target_country)
    return billing_for_country(ext.target_country, variant=ext._billing_variant)


def checkout_update_taxes(ext, cs_id: str, processor_entity: str) -> bool:
    """Optionally sync billing/tax region via /checkout/taxes (provider 代理)."""
    try:
        taxes_proxy = ext._prepare_stage_proxy("provider", ext.provider_proxy)
    except Exception as e:
        ext._record_stage_result("provider", ext.provider_proxy, False, str(e))
        ext._log("promotion", f"checkout/taxes provider proxy failed (ignored): {e}")
        return False
    billing = ext._billing_identity()
    body = {
        "checkout_session_id": cs_id,
        "checkout_email": billing["email"],
        "billing_country": ext.target_country,
        "billing_name": f"{billing['name'][0]} {billing['name'][1]}",
        "currency": ext.currency,
        "tax_id": None,
        "processor_entity": processor_entity,
        "billing_address": {
            "line1": billing["street"],
            "city": billing["city"],
            "country": ext.target_country,
            "postal_code": billing["postal"],
        },
    }
    extra_headers = {
        "Referer": ext._checkout_page_url(cs_id, processor_entity),
        "x-openai-target-path": "/backend-api/payments/checkout/taxes",
        "x-openai-target-route": "/backend-api/payments/checkout/taxes",
    }
    try:
        r = _checkout_post(
            endpoints.CHATGPT_CHECKOUT_TAXES,
            body,
            ext.access_token,
            ext.cookie_header,
            taxes_proxy,
            CHATGPT_TIMEOUT,
            extra_headers=extra_headers,
        )
    except Exception as e:
        ext._log("promotion", f"checkout/taxes 请求异常 (忽略): {e}")
        return False
    if r.status_code >= 400:
        ext._log("promotion", f"checkout/taxes 失败 {r.status_code}: {r.text[:200]} (忽略)")
        return False
    ext._log("promotion", "checkout/taxes 同步成功")
    return True
