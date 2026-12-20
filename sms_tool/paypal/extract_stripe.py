"""PayPal PPLinkExtractor stage functions (split out of ``paypal/extract.py``)."""

from __future__ import annotations

from ..payment.wire import CheckoutNotZeroDueError
from ..payment.wire import PayPalCapabilityError
from ..payment.wire import PayPalHttpError
from urllib.parse import quote
import random
import uuid

from ..payment.pp_link_helpers import (
    STRIPE_VERSION,
    DEFAULT_TIMEOUT,
    stripe_confirm_error_diagnostics,
    stripe_amount_details,
)


from .proxy import (
    redact_proxy_url,
)

from ..transport import endpoints


def stripe_init(ext, cs_id: str, *, enforce_zero: bool | None = None) -> dict:
    ext._active_stage = "stripe_init"
    ext._log("stripe_init", f"Stage 2: proxy={redact_proxy_url(ext.stripe_init_proxy)} Stripe init")
    stripe = ext._set_stripe_proxy(ext.stripe_init_proxy)
    body = ext._checkout_contract().stripe_init_payload(
        ext.stripe_pk,
        stripe_version=STRIPE_VERSION,
        stripe_js_id=ext.stripe_js_id,
    )
    init_url = endpoints.stripe_payment_page(cs_id, "init")
    r = stripe.post(init_url, data=body, timeout=DEFAULT_TIMEOUT)
    if r.status_code >= 400:
        raise PayPalHttpError(
            "stripe_init",
            init_url,
            r,
            retryable=r.status_code in {408, 425, 429} or r.status_code >= 500,
        )
    init = r.json()
    amount_info = stripe_amount_details(init)
    amount = amount_info.get("amount")
    ext._log(
        "stripe_init", f"amount={amount} currency={amount_info.get('currency')} source={amount_info.get('source')}"
    )
    ext.proxy_state.record_zero_result(ext.checkout_proxy, ext.checkout_country, amount)
    # amount is None = Stripe 响应里没取到金额证据，属于协议模糊。
    # 不能用 `None != 0 == True` 误判成非零、误杀可能可用的 0 元 checkout；
    # 也不能当成 0 元放行（不知道真实金额）。归一为 not_zero_due 但带 unknown 标记，
    # 由上层交账/对账决定。
    if enforce_zero is None:
        enforce_zero = ext.require_zero
    if enforce_zero and ext.require_zero and amount is not None and amount != 0:
        raise CheckoutNotZeroDueError(amount, amount_info.get("currency", ""))
    if enforce_zero and ext.require_zero and amount is None:
        ext._log("stripe_init", "amount not present in stripe init response; treating as inconclusive zero-due check")
        raise CheckoutNotZeroDueError(None, amount_info.get("currency", ""))
    # 检查 PayPal 是否可用
    pm_types = init.get("payment_method_types") or []
    if pm_types and "paypal" not in [str(t).lower() for t in pm_types]:
        raise PayPalCapabilityError(f"当前 checkout 不支持 PayPal, 可用: {pm_types}")
    return init


def create_payment_method(ext, cs_id: str) -> str:
    ext._active_stage = "payment_method"
    ext._log("payment_method", f"创建 PayPal payment_method")
    stripe = ext._set_stripe_proxy(ext.payment_method_proxy)
    billing = ext._billing_identity()
    body = {
        "type": "paypal",
        "billing_details[name]": f"{billing['name'][0]} {billing['name'][1]}",
        "billing_details[email]": billing["email"],
        "billing_details[address][country]": billing["country"],
        "billing_details[address][line1]": billing["street"],
        "billing_details[address][city]": billing["city"],
        "billing_details[address][state]": billing["state"],
        "billing_details[address][postal_code]": billing["postal"],
        "payment_user_agent": f"stripe.js/{ext.runtime_version}; stripe-js-v3/{ext.runtime_version}; payment-element; deferred-intent",
        "referrer": endpoints.CHATGPT_BASE,
        "time_on_page": str(random.randint(25000, 55000)),
        "client_attribution_metadata[client_session_id]": ext.stripe_js_id,
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "client_attribution_metadata[merchant_integration_source]": "elements",
        "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
        "client_attribution_metadata[merchant_integration_version]": "2021",
        "client_attribution_metadata[payment_intent_creation_flow]": "deferred",
        "client_attribution_metadata[payment_method_selection_flow]": "automatic",
        "client_attribution_metadata[merchant_integration_additional_elements][0]": "payment",
        "guid": uuid.uuid4().hex,
        "muid": uuid.uuid4().hex,
        "sid": uuid.uuid4().hex,
        "key": ext.stripe_pk,
        "_stripe_version": STRIPE_VERSION,
    }
    r = stripe.post(endpoints.STRIPE_PAYMENT_METHODS, data=body, timeout=DEFAULT_TIMEOUT)
    if r.status_code != 200:
        raise PayPalHttpError(
            "payment_method",
            endpoints.STRIPE_PAYMENT_METHODS,
            r,
            retryable=r.status_code in {408, 425, 429} or r.status_code >= 500,
        )
    pm_id = r.json().get("id", "")
    if not pm_id.startswith("pm_"):
        raise Exception(f"payment_method 响应异常: {r.text[:200]}")
    ext._log("payment_method", f"pm_id={pm_id}")
    return pm_id


def stripe_confirm(ext, cs_id: str, pm_id: str, init: dict) -> dict:
    ext._active_stage = "confirm"
    ext._log("confirm", "Stripe confirm")
    stripe = ext._set_stripe_proxy(ext.confirm_proxy)
    processor_entity = "openai_llc" if ext.checkout_country == "US" else "openai_ie"
    chatgpt_return = endpoints.chatgpt_checkout_verify(cs_id, processor_entity)
    hosted_url = str(init.get("stripe_hosted_url") or "")
    if hosted_url:
        hosted_url = hosted_url.replace("checkout.stripe.com", "pay.openai.com")
    else:
        hosted_url = f"{endpoints.OPENAI_PAY_BASE}/c/pay/{cs_id}?returned_from_redirect=true&ui_mode=custom&return_url={quote(chatgpt_return, safe='')}"
    return_url = hosted_url

    amount_info = stripe_amount_details(init)
    expected = str(amount_info.get("amount") if amount_info.get("amount") is not None else 0)

    body = {
        "guid": uuid.uuid4().hex,
        "muid": uuid.uuid4().hex,
        "sid": uuid.uuid4().hex,
        "payment_method": pm_id,
        "init_checksum": str(init.get("init_checksum") or ""),
        "version": ext.runtime_version,
        "expected_amount": expected,
        "expected_payment_method_type": "paypal",
        "return_url": return_url,
        "elements_session_client[session_id]": ext.elements_session_id,
        "elements_session_client[locale]": "en",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[stripe_js_id]": ext.stripe_js_id,
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_options_client[saved_payment_method][enable_save]": "never",
        "elements_options_client[saved_payment_method][enable_redisplay]": "never",
        "client_attribution_metadata[client_session_id]": ext.stripe_js_id,
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "client_attribution_metadata[checkout_config_id]": ext.elements_session_config_id,
        "client_attribution_metadata[elements_session_id]": ext.elements_session_id,
        "client_attribution_metadata[elements_session_config_id]": ext.elements_session_config_id,
        "client_attribution_metadata[merchant_integration_source]": "checkout",
        "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
        "client_attribution_metadata[merchant_integration_version]": "custom",
        "client_attribution_metadata[payment_intent_creation_flow]": "deferred",
        "client_attribution_metadata[payment_method_selection_flow]": "automatic",
        "client_attribution_metadata[merchant_integration_additional_elements][0]": "payment",
        "client_attribution_metadata[merchant_integration_additional_elements][1]": "address",
        "consent[terms_of_service]": "accepted",
        "key": ext.stripe_pk,
        "_stripe_version": STRIPE_VERSION,
    }
    confirm_url = endpoints.stripe_payment_page(cs_id, "confirm")
    r = stripe.post(confirm_url, data=body, timeout=DEFAULT_TIMEOUT)
    if r.status_code >= 400:
        diagnostics = stripe_confirm_error_diagnostics(r, cs_id, pm_id, init)
        ext._log("confirm", diagnostics)
        raise PayPalHttpError(
            "confirm",
            confirm_url,
            r,
            retryable=r.status_code in {408, 425, 429} or r.status_code >= 500,
        )
    return r.json()
