"""Shared request and response contracts for ChatGPT Checkout and Stripe init."""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Any, Iterable

from .catalog import PAYMENT_METHODS as CATALOG_PAYMENT_METHODS
from ..kernel.payment_contract import BILLING_REGIONS, EXTRA_MARKET_PROFILES
from ..kernel.promotion_states import TEAM_TRIAL_CAMPAIGN_ID as TEAM_TRIAL_CAMPAIGN_ID
from .protocol_codec import billing_currency_for as billing_currency_for, load_native_module
from ..transport import endpoints

_NATIVE_CHECKOUT_CONTRACT = load_native_module(
    "sms-payment-rs",
    "sms_payment_rs.checkout_contract_parse",
    "RUST_ANYTHING_UNIT_CHECKOUT_CONTRACT_PARSE",
)
_NATIVE_EXTRACT_CAPABILITY_EVIDENCE = getattr(_NATIVE_CHECKOUT_CONTRACT, "extract_stripe_capability_evidence", None)


CHECKOUT_PATH = "/backend-api/payments/checkout"
CHECKOUT_URL = f"{endpoints.CHATGPT_BASE}{CHECKOUT_PATH}"
CHATGPT_BASE = endpoints.CHATGPT_BASE
CHATGPT_CHECKOUT_API = endpoints.CHATGPT_CHECKOUT_API
CHATGPT_CHECKOUT_CONFIRM = endpoints.CHATGPT_CHECKOUT_CONFIRM
CHATGPT_CHECKOUT_SESSION_ACK = endpoints.CHATGPT_CHECKOUT_SESSION_ACK
CHATGPT_CHECKOUT_TAXES = endpoints.CHATGPT_CHECKOUT_TAXES
CHATGPT_CHECKOUT_UPDATE_TAX_ID = endpoints.CHATGPT_CHECKOUT_UPDATE_TAX_ID
CHATGPT_STRIPE_CLIENT_BOOTSTRAP = f"{endpoints.CHATGPT_BACKEND_API}/payments/stripe_client_bootstrap"
CHATGPT_SUBSCRIPTIONS = endpoints.CHATGPT_SUBSCRIPTIONS
CHATGPT_SUBSCRIPTION_UPDATE = endpoints.CHATGPT_SUBSCRIPTION_UPDATE
CHATGPT_SUBSCRIPTION_UPDATE_PREVIEW = endpoints.CHATGPT_SUBSCRIPTION_UPDATE_PREVIEW
CHATGPT_CHECKOUT_PRICING_CONFIG = endpoints.CHATGPT_CHECKOUT_PRICING_CONFIG
OPENAI_PAY_BASE = endpoints.OPENAI_PAY_BASE
STRIPE_API_BASE = endpoints.STRIPE_API_BASE
STRIPE_CONFIRMATION_TOKENS = endpoints.STRIPE_CONFIRMATION_TOKENS
STRIPE_ELEMENTS_SESSIONS = endpoints.STRIPE_ELEMENTS_SESSIONS
STRIPE_JS_ORIGIN = endpoints.STRIPE_JS_ORIGIN
STRIPE_PAYMENT_INTENTS = endpoints.STRIPE_PAYMENT_INTENTS
STRIPE_PAYMENT_METHODS = endpoints.STRIPE_PAYMENT_METHODS
STRIPE_PAYMENT_PAGES = endpoints.STRIPE_PAYMENT_PAGES
STRIPE_SETUP_INTENTS = endpoints.STRIPE_SETUP_INTENTS
STRIPE_3DS2_AUTHENTICATE = endpoints.STRIPE_3DS2_AUTHENTICATE
chatgpt_checkout_page = endpoints.chatgpt_checkout_page
chatgpt_checkout_verify = endpoints.chatgpt_checkout_verify
openai_pay_page = endpoints.openai_pay_page
stripe_payment_page = endpoints.stripe_payment_page
STRIPE_INIT_URL = endpoints.STRIPE_API_BASE + "/v1/payment_pages/{checkout_session_id}/init"
DEFAULT_STRIPE_VERSION = "2025-03-31.basil; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1"


class CheckoutContractError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        error_code: str = "checkout_contract_invalid",
        error_stage: str = "checkout_contract",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.error_stage = error_stage
        self.retryable = retryable


@dataclass(frozen=True)
class PaymentMethodProfile:
    key: str
    stripe_type: str
    country: str
    currency: str
    payment_locale: str
    browser_locale: str
    browser_timezone: str


@dataclass(frozen=True)
class BrowserProfile:
    browser_locale: str
    browser_timezone: str


# Egress country -> browser locale/timezone presented to Stripe.  A checkout
# created from a JP exit must not advertise an unrelated timezone, so callers
# that pick a country at runtime resolve the pair here instead of hardcoding one.
# Derived straight from ``kernel.payment_contract`` (single source of truth
# shared with ``protocol_codec.BILLING_REGIONS`` and ``wire.CURRENCY_MAP``).
COUNTRY_BROWSER_PROFILES: dict[str, BrowserProfile] = {
    **{code: BrowserProfile(locale, tz) for code, _label, _cur, locale, tz in BILLING_REGIONS},
    **{code: BrowserProfile(locale, tz) for code, _cur, locale, tz in EXTRA_MARKET_PROFILES},
}
DEFAULT_BROWSER_PROFILE = BrowserProfile("en-US", "America/New_York")


def browser_profile_for_country(country: Any) -> BrowserProfile:
    """Resolve the browser locale/timezone pair advertised for an egress country."""
    key = str(country or "").strip().upper()
    return COUNTRY_BROWSER_PROFILES.get(key, DEFAULT_BROWSER_PROFILE)


PAYMENT_METHOD_PROFILES: dict[str, PaymentMethodProfile] = {
    key: PaymentMethodProfile(
        key,
        definition.stripe_type,
        definition.country,
        definition.currency,
        definition.payment_locale,
        browser_profile_for_country(definition.country).browser_locale,
        browser_profile_for_country(definition.country).browser_timezone,
    )
    for key, definition in CATALOG_PAYMENT_METHODS.items()
}


# Canonical Plus trial campaign id. Single source: every stage/adapter
# defaults to this constant instead of repeating the literal (2026-09-12 scan:
# the literal was hardcoded in 6+ modules; renaming the campaign used to be a
# multi-file sweep with silent misses).
PLUS_TRIAL_CAMPAIGN_ID = "plus-1-month-free"

# Canonical ChatGPT subscription checkout plan mapping (short alias -> API plan_name).
CHECKOUT_PLAN_NAMES: dict[str, str] = {
    "plus": "chatgptplusplan",
    "go": "chatgptgoplan",
    "pro_lite": "chatgptprolite",
    "pro": "chatgptpro",
    "pro_max": "chatgptpromax",
    "team": "chatgptteamplan",
}
_CHECKOUT_PLAN_REVERSE: dict[str, str] = {api: key for key, api in CHECKOUT_PLAN_NAMES.items()}


def normalize_checkout_plan(plan: Any) -> tuple[str, str]:
    """Return ``(canonical_key, api_plan_name)`` for Plus/Go/Pro/Team checkout creation."""
    raw = str(plan or "").strip().lower().replace("-", "_").replace(" ", "_")
    if raw in CHECKOUT_PLAN_NAMES:
        return raw, CHECKOUT_PLAN_NAMES[raw]
    if raw in _CHECKOUT_PLAN_REVERSE:
        key = _CHECKOUT_PLAN_REVERSE[raw]
        return key, CHECKOUT_PLAN_NAMES[key]
    raise CheckoutContractError(f"unsupported checkout plan: {plan}", error_code="unsupported_checkout_plan")


def build_plan_checkout_payload(
    *,
    plan: str = "plus",
    country: str = "US",
    currency: str = "",
    promo: bool = False,
    promo_campaign_id: str = "",
    promo_code: str = "",
    workspace_name: str = "",
    seat_quantity: int = 5,
    price_interval: str = "month",
    checkout_ui_mode: str = "",
    entry_point: str = "",
    purchase_attempt_id: str = "",
) -> dict[str, Any]:
    """Build a native ``POST /backend-api/payments/checkout`` payload for Plus/Go/Pro/Team."""
    plan_key, plan_name = normalize_checkout_plan(plan)
    billing_country = str(country or "US").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}", billing_country):
        raise CheckoutContractError("country must be a two-letter country code")
    billing_currency = str(currency or billing_currency_for(billing_country)).strip().upper()
    if not re.fullmatch(r"[A-Z]{3}", billing_currency):
        raise CheckoutContractError("currency must be a three-letter currency code")

    if plan_key == "team":
        seats = max(2, min(int(seat_quantity or 5), 100))
        interval = "year" if str(price_interval or "").strip().lower() == "year" else "month"
        code = str(promo_code or "").strip()
        campaign = str(promo_campaign_id or "").strip()
        if code.lower() == TEAM_TRIAL_CAMPAIGN_ID:
            campaign = TEAM_TRIAL_CAMPAIGN_ID
            code = ""
        team_data = {
            "workspace_name": (str(workspace_name or "").strip() or "Team Workspace")[:80],
            "price_interval": interval,
            "seat_quantity": seats,
        }
        billing = {"country": billing_country, "currency": billing_currency}
        if campaign:
            ui_mode = str(checkout_ui_mode or "hosted").strip().lower()
            if ui_mode not in {"hosted", "redirect", "custom"}:
                raise CheckoutContractError("checkout_ui_mode must be hosted, redirect, or custom")
            return {
                "entry_point": entry_point or "team_workspace_purchase_modal",
                "plan_name": plan_name,
                "team_plan_data": team_data,
                "billing_details": billing,
                "cancel_url": f"{CHATGPT_BASE}/#pricing",
                "checkout_ui_mode": ui_mode,
                "promo_campaign": {
                    "promo_campaign_id": campaign[:120],
                    "is_coupon_from_query_param": True,
                },
            }
        ui_mode = str(checkout_ui_mode or "redirect").strip().lower()
        if ui_mode not in {"hosted", "redirect", "custom"}:
            raise CheckoutContractError("checkout_ui_mode must be hosted, redirect, or custom")
        body: dict[str, Any] = {
            "entry_point": entry_point or "team_workspace_purchase_modal",
            "plan_name": plan_name,
            "billing_details": billing,
            "cancel_url": f"{CHATGPT_BASE}/",
            "checkout_ui_mode": ui_mode,
            "check_card_proxy": True,
            "team_plan_data": team_data,
        }
        if code:
            body["promo_code"] = code[:80]
        return body

    ui_mode = str(checkout_ui_mode or "custom").strip().lower()
    if ui_mode not in {"custom", "hosted"}:
        raise CheckoutContractError("checkout_ui_mode must be custom or hosted")
    body = {
        "entry_point": entry_point or "all_plans_pricing_modal",
        "plan_name": plan_name,
        "billing_details": {"country": billing_country, "currency": billing_currency},
        "checkout_source": "chatgpt_web_merged",
        "supports_saved_payment_link": True,
        "checkout_appearance": "light",
        "cancel_url": f"{CHATGPT_BASE}/?cta_tab=personal",
        "purchase_attempt_id": str(purchase_attempt_id or uuid.uuid4()),
        "checkout_ui_mode": ui_mode,
    }
    campaign = str(promo_campaign_id or "").strip()[:120]
    if promo or campaign:
        body["promo_campaign"] = {
            "promo_campaign_id": campaign or PLUS_TRIAL_CAMPAIGN_ID,
            "is_coupon_from_query_param": False,
        }
    return body


@dataclass(frozen=True)
class CheckoutRequestContract:
    payment_method: str
    billing_country: str
    currency: str
    payment_locale: str
    browser_locale: str
    browser_timezone: str
    entry_point: str = "all_plans_pricing_modal"
    plan_name: str = "chatgptplusplan"
    promo_campaign_id: str = PLUS_TRIAL_CAMPAIGN_ID
    checkout_ui_mode: str = "custom"

    @classmethod
    def for_payment_method(
        cls,
        payment_method: str,
        *,
        billing_country: str = "",
        currency: str = "",
        payment_locale: str = "",
        browser_locale: str = "",
        browser_timezone: str = "",
        promo_campaign_id: str = PLUS_TRIAL_CAMPAIGN_ID,
        checkout_ui_mode: str = "custom",
    ) -> "CheckoutRequestContract":
        key = str(payment_method or "").strip().lower().replace("-", "_")
        profile = PAYMENT_METHOD_PROFILES.get(key)
        if profile is None:
            raise CheckoutContractError(f"unsupported payment method contract: {payment_method}")
        contract = cls(
            payment_method=profile.key,
            billing_country=str(billing_country or profile.country).strip().upper(),
            currency=str(currency or profile.currency).strip().upper(),
            payment_locale=str(payment_locale or profile.payment_locale).strip(),
            browser_locale=str(browser_locale or profile.browser_locale).strip(),
            browser_timezone=str(browser_timezone or profile.browser_timezone).strip(),
            promo_campaign_id=str(promo_campaign_id or "").strip(),
            checkout_ui_mode=str(checkout_ui_mode or "custom").strip(),
        )
        contract.validate()
        return contract

    @property
    def stripe_payment_method(self) -> str:
        return PAYMENT_METHOD_PROFILES[self.payment_method].stripe_type

    def validate(self) -> None:
        if not re.fullmatch(r"[A-Z]{2}", self.billing_country):
            raise CheckoutContractError("billing_country must be a two-letter country code")
        if not re.fullmatch(r"[A-Z]{3}", self.currency):
            raise CheckoutContractError("currency must be a three-letter currency code")
        if self.checkout_ui_mode not in {"custom", "hosted"}:
            raise CheckoutContractError("checkout_ui_mode must be custom or hosted")

    def checkout_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "entry_point": self.entry_point,
            "plan_name": self.plan_name,
            "billing_details": {
                "country": self.billing_country,
                "currency": self.currency,
            },
            "checkout_ui_mode": self.checkout_ui_mode,
        }
        if self.promo_campaign_id:
            payload["promo_campaign"] = {
                "promo_campaign_id": self.promo_campaign_id,
                "is_coupon_from_query_param": False,
            }
        return payload

    def stripe_init_payload(
        self,
        publishable_key: str,
        *,
        stripe_version: str = DEFAULT_STRIPE_VERSION,
        stripe_js_id: str = "",
    ) -> dict[str, str]:
        key = str(publishable_key or "").strip()
        if not key.startswith("pk_"):
            raise CheckoutContractError(
                "checkout response did not contain a Stripe publishable key",
                error_code="checkout_publishable_key_missing",
                error_stage="checkout_response",
            )
        return {
            "browser_locale": self.browser_locale,
            "browser_timezone": self.browser_timezone,
            "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
            "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
            "elements_session_client[elements_init_source]": "custom_checkout",
            "elements_session_client[referrer_host]": "chatgpt.com",
            "elements_session_client[stripe_js_id]": stripe_js_id or str(uuid.uuid4()),
            "elements_session_client[locale]": self.payment_locale,
            "elements_session_client[is_aggregation_expected]": "false",
            "elements_options_client[saved_payment_method][enable_save]": "never",
            "elements_options_client[saved_payment_method][enable_redisplay]": "never",
            "key": key,
            "_stripe_version": stripe_version,
        }


@dataclass(frozen=True)
class CheckoutSessionContract:
    checkout_session_id: str
    processor_entity: str
    publishable_key: str

    @classmethod
    def from_payload(
        cls,
        payload: Any,
        *,
        billing_country: str,
        fallback_publishable_key: str = "",
    ) -> "CheckoutSessionContract":
        if not isinstance(payload, dict):
            raise CheckoutContractError(
                "checkout response must be a JSON object",
                error_code="checkout_bad_response",
                error_stage="checkout_response",
                retryable=True,
            )
        session_id = str(
            payload.get("checkout_session_id") or payload.get("session_id") or payload.get("id") or ""
        ).strip()
        if not session_id.startswith(("cs_", "oaics_")):
            raise CheckoutContractError(
                "checkout response did not contain a supported session id",
                error_code="checkout_session_missing",
                error_stage="checkout_response",
                retryable=True,
            )
        processor = str(payload.get("processor_entity") or "").strip()
        if not processor:
            processor = "openai_llc" if billing_country.upper() == "US" else "openai_ie"
        publishable_key = str(payload.get("publishable_key") or fallback_publishable_key or "").strip()
        return cls(session_id, processor, publishable_key)


@dataclass(frozen=True)
class StripeCapabilityEvidence:
    amount_minor: int | None
    currency: str
    currency_present: bool
    payment_method_types: tuple[str, ...]
    ordered_payment_method_types: tuple[str, ...]
    custom_payment_methods: tuple[str, ...]
    offer_state: str
    discount_breakdown: tuple[int | None, int | None, int | None] = (None, None, None)
    amount_observations: tuple[tuple[str, int], ...] = ()

    @classmethod
    def from_payload(cls, payload: Any, *, fallback_currency: str = "") -> "StripeCapabilityEvidence":
        if not isinstance(payload, dict):
            raise CheckoutContractError(
                "Stripe init response must be a JSON object",
                error_code="stripe_init_bad_response",
                error_stage="stripe_init",
                retryable=True,
            )
        return cls(*extract_stripe_capability_evidence(payload, fallback_currency=fallback_currency))

    def classification_for(self, stripe_payment_method: str) -> tuple[str, bool | None]:
        expected = normalize_payment_method_token(stripe_payment_method)
        if expected in self.payment_method_types:
            return "eligible", True
        if self.payment_method_types:
            return "ineligible", False
        return "unknown", None


def extract_stripe_capability_evidence(
    payload: dict[str, Any],
    *,
    fallback_currency: str = "",
) -> tuple[
    int | None,
    str,
    bool,
    tuple[str, ...],
    tuple[str, ...],
    tuple[str, ...],
    str,
    tuple[int | None, int | None, int | None],
    tuple[tuple[str, int], ...],
]:
    if _NATIVE_EXTRACT_CAPABILITY_EVIDENCE is not None and isinstance(payload, dict):
        try:
            return _NATIVE_EXTRACT_CAPABILITY_EVIDENCE(payload, str(fallback_currency or ""))
        except (TypeError, ValueError):
            pass
    standard = _dedupe(
        (
            *_collect_method_group(payload, "payment_method_types"),
            *_collect_method_group(payload, "payment_method_specs"),
        )
    )
    ordered = _collect_method_group(payload, "ordered_payment_method_types")
    custom = _collect_method_group(payload, "custom_payment_methods")
    custom = _dedupe((*custom, *_collect_method_group(payload, "customPaymentMethods")))
    methods = tuple(_dedupe((*standard, *ordered, *custom)))
    amount = _extract_amount_minor(payload)
    raw_currency = _extract_currency(payload)
    currency = raw_currency or str(fallback_currency or "").upper()
    subtotal, discount, _total = discount_breakdown(payload)
    discounted = bool(subtotal and subtotal > 0 and discount and discount > 0)
    if amount == 0 and discounted:
        offer_state = "discounted_zero_due"
    elif amount == 0:
        offer_state = "zero_due"
    elif amount is not None:
        offer_state = "nonzero_due"
    else:
        offer_state = "unknown_amount"
    return (
        amount,
        currency,
        bool(raw_currency),
        methods,
        tuple(ordered),
        tuple(custom),
        offer_state,
        (subtotal, discount, _total),
        tuple(amount_observations(payload)),
    )


def normalize_payment_method_token(value: Any) -> str:
    token = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "kakao": "kakao_pay",
        "card_payment": "card",
        "direct_card": "card",
        "go_pay": "gopay",
        "grab_pay": "grabpay",
    }
    return aliases.get(token, token)


def _collect_method_group(payload: Any, key: str) -> list[str]:
    values: list[str] = []
    for group in _values_for_key(payload, key):
        if not isinstance(group, list):
            continue
        for item in group:
            if isinstance(item, str):
                token = normalize_payment_method_token(item)
                if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", token) and not token.startswith("cpmt_"):
                    values.append(token)
            elif isinstance(item, dict):
                for candidate_key in ("type", "payment_method_type", "name", "id"):
                    candidate = item.get(candidate_key)
                    token = normalize_payment_method_token(candidate)
                    if re.fullmatch(r"[a-z][a-z0-9_]{0,31}", token) and not token.startswith("cpmt_"):
                        values.append(token)
                        break
    return _dedupe(values)


def _values_for_key(value: Any, target: str, *, depth: int = 0) -> Iterable[Any]:
    if depth > 10:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if str(key).lower() == target:
                yield item
            if isinstance(item, (dict, list)):
                yield from _values_for_key(item, target, depth=depth + 1)
    elif isinstance(value, list):
        for item in value:
            if isinstance(item, (dict, list)):
                yield from _values_for_key(item, target, depth=depth + 1)


def _extract_amount_minor(payload: dict[str, Any]) -> int | None:
    observed = payable_amount(payload)
    return observed[1] if observed is not None else None


#: Wrapper keys a Stripe/Checkout payload nests its state under (outer first).
_WRAPPER_KEYS = (
    "checkout_session",
    "checkoutSession",
    "session",
    "checkout",
    "data",
    "result",
    "payload",
    "response",
    "checkout_state",
    "checkoutState",
    "checkout_snapshot",
    "checkoutSnapshot",
)

#: "How much is actually due" fields, most authoritative first.  Deliberately
#: excludes ``total.taxInclusive``: it is a tax component, not the payable total,
#: and treating it as authoritative reports a discounted checkout as 0.
PAYABLE_AMOUNT_PATHS: tuple[tuple[str, ...], ...] = (
    ("total_summary", "due"),
    ("invoice", "amount_due"),
    ("elements_options", "amount"),
    ("payment_intent", "amount"),
    ("amount_due",),
    ("checkout_amount_minor",),
    ("amount_total",),
    ("total", "due"),
    ("total", "total"),
)

#: Every field that *looks like* an amount, for a consistency observation only.
AMOUNT_OBSERVATION_PATHS: tuple[tuple[str, ...], ...] = (
    ("total_summary", "due"),
    ("invoice", "amount_due"),
    ("amount_due",),
    ("amount_total",),
    ("total", "due"),
    ("total", "total"),
    ("total", "taxInclusive"),
)


def _walk_wrapped_dicts(payload: Any) -> list[dict[str, Any]]:
    """Expand the wrapper keys into every candidate state dict (outer first)."""
    out: list[dict[str, Any]] = []
    visited: set[int] = set()

    def visit(value: Any) -> None:
        if not isinstance(value, dict) or id(value) in visited:
            return
        visited.add(id(value))
        out.append(value)
        for key in _WRAPPER_KEYS:
            nested = value.get(key)
            if isinstance(nested, dict):
                visit(nested)

    visit(payload)
    return out


def _nested_amount(payload: dict[str, Any], path: tuple[str, ...]) -> int | None:
    value: Any = payload
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return _minor_units(value)


def payable_amount(payload: Any) -> tuple[str, int] | None:
    """First authoritative ``(path, minor_amount)`` pair found, or ``None``."""
    for node in _walk_wrapped_dicts(payload):
        for path in PAYABLE_AMOUNT_PATHS:
            amount = _nested_amount(node, path)
            if amount is not None:
                return ".".join(path), amount
    return None


def discount_breakdown(payload: Any) -> tuple[int | None, int | None, int | None]:
    """``(subtotal, discount, total)`` from the first ``total`` block carrying any.

    Separates a genuinely discounted zero-due checkout from a checkout whose
    amount simply could not be read.
    """
    subtotal = discount = total = None
    for node in _walk_wrapped_dicts(payload):
        block = node.get("total")
        if not isinstance(block, dict):
            continue
        if subtotal is None:
            subtotal = _minor_units(block.get("subtotal"))
        if discount is None:
            discount = _minor_units(block.get("discount"))
        if total is None:
            total = _minor_units(block.get("total"))
    return subtotal, discount, total


def amount_observations(payload: Any) -> list[tuple[str, int]]:
    """Every amount-shaped field as ``(path, minor_amount)``, de-duplicated.

    Diagnostic only: the authoritative value comes from :func:`payable_amount`.
    """
    observations: list[tuple[str, int]] = []
    for node in _walk_wrapped_dicts(payload):
        for path in AMOUNT_OBSERVATION_PATHS:
            amount = _nested_amount(node, path)
            if amount is not None:
                observations.append((".".join(path), amount))
    return list(dict.fromkeys(observations))


def _minor_units(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(round(value))
    if isinstance(value, str):
        text = value.strip().replace(",", "")
        if re.fullmatch(r"-?\d+", text):
            return int(text)
    if isinstance(value, dict):
        for key in ("amount", "value", "unit_amount", "amount_minor"):
            if key in value and (parsed := _minor_units(value[key])) is not None:
                return parsed
    return None


def _extract_currency(payload: Any) -> str:
    for key in ("currency", "currency_code"):
        for value in _values_for_key(payload, key):
            if isinstance(value, str) and re.fullmatch(r"[A-Za-z]{3}", value.strip()):
                return value.strip().upper()
    return ""


def _dedupe(values: Iterable[str]) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value and value not in seen:
            seen.add(value)
            output.append(value)
    return output
