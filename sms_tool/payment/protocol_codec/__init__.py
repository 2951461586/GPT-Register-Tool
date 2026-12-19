"""Pure offline protocol-payment codecs, billing catalog, and Stripe classifiers.

Migrated from TeamGo's pure protocol helpers (``hosted_timing``, ``money``,
``billing``, ``countries``, ``tokenize``, ``chatgpt``, ``stripe_protocol``) with
zero network I/O, zero CAPTCHA solving, and an optional ``rust-anything`` PyO3
accelerator (``rust/sms-payment-rs``).

The implementation is split by responsibility so each codec stays small:

* :mod:`.js_codec` -- Hosted Checkout ``rv_timestamp`` codec & Stripe.js build-field extractor
* :mod:`.money` -- zero-decimal currencies, checkout quotes, minor-unit amounts
* :mod:`.card` -- card validation & secret scrubbing
* :mod:`.billing` -- 25-region billing catalog and synthetic address generator
* :mod:`.checkout` -- Stripe / ChatGPT ID parsers & outcome classification
* :mod:`.elements` -- ``/v1/elements/sessions`` context projection
"""

from __future__ import annotations

from . import native_handles as native_handles
from .native_handles import (
    _NATIVE_DECODE_RV_TIMESTAMP_DICT as _NATIVE_DECODE_RV_TIMESTAMP_DICT,
    _NATIVE_ENCODE_RV_TIMESTAMP as _NATIVE_ENCODE_RV_TIMESTAMP,
    _NATIVE_EXTRACT_RV_BUILD_FIELDS_DICT as _NATIVE_EXTRACT_RV_BUILD_FIELDS_DICT,
    _NATIVE_NORMALIZE_CARD as _NATIVE_NORMALIZE_CARD,
    _NATIVE_PAYMENT_INTENT_FROM_CONFIRM as _NATIVE_PAYMENT_INTENT_FROM_CONFIRM,
    _NATIVE_PROJECT_ELEMENTS_CONTEXT as _NATIVE_PROJECT_ELEMENTS_CONTEXT,
    _NATIVE_PROTOCOL_PAYMENT as _NATIVE_PROTOCOL_PAYMENT,
    _NATIVE_QUOTE_FROM_PAYLOAD_STR as _NATIVE_QUOTE_FROM_PAYLOAD_STR,
    _NATIVE_RV_TIMESTAMP_FROM_SCRIPT as _NATIVE_RV_TIMESTAMP_FROM_SCRIPT,
    _NATIVE_SCALAR_TYPES as _NATIVE_SCALAR_TYPES,
    load_native_module as load_native_module,
)
from .billing import (
    BILLING_REGIONS as BILLING_REGIONS,
    billing_address_for as billing_address_for,
    billing_currency_for as billing_currency_for,
    billing_locale_for as billing_locale_for,
    billing_timezone_for as billing_timezone_for,
    stripe_billing_details as stripe_billing_details,
)
from .card import (
    normalize_card as normalize_card,
    scrub_card_secrets as scrub_card_secrets,
)
from .checkout import (
    checkout_confirm_blocked as checkout_confirm_blocked,
    checkout_confirm_message as checkout_confirm_message,
    classify_stripe_outcome as classify_stripe_outcome,
    decline_message as decline_message,
    intent_id_from_secret as intent_id_from_secret,
    nested_intent_status as nested_intent_status,
    openai_internal_checkout_id as openai_internal_checkout_id,
    payment_intent_from_confirm as payment_intent_from_confirm,
    payment_page_settled as payment_page_settled,
    processor_from_checkout_url as processor_from_checkout_url,
    public_checkout_id as public_checkout_id,
    raw_confirm_may_be_blocked as raw_confirm_may_be_blocked,
    raw_json_text_of_response as raw_json_text_of_response,
    stripe_checkout_id as stripe_checkout_id,
    submission_failure_detail as submission_failure_detail,
    submission_state as submission_state,
)
from .elements import project_elements_context as project_elements_context
from .js_codec import (
    RVBuildFields as RVBuildFields,
    _decode_rv_timestamp_dict as _decode_rv_timestamp_dict,
    _extract_rv_build_fields_dict as _extract_rv_build_fields_dict,
    decode_rv_timestamp as decode_rv_timestamp,
    encode_rv_timestamp as encode_rv_timestamp,
    extract_rv_build_fields as extract_rv_build_fields,
    rv_timestamp_from_script as rv_timestamp_from_script,
)
from .money import (
    ZERO_DECIMAL_CURRENCIES as ZERO_DECIMAL_CURRENCIES,
    _quote_from_payload_str as _quote_from_payload_str,
    expected_amount_minor as expected_amount_minor,
    minor_units_from_amount as minor_units_from_amount,
    quote_from_payload as quote_from_payload,
)

__all__ = [
    "BILLING_REGIONS",
    "RVBuildFields",
    "ZERO_DECIMAL_CURRENCIES",
    "billing_address_for",
    "billing_currency_for",
    "billing_locale_for",
    "billing_timezone_for",
    "checkout_confirm_blocked",
    "checkout_confirm_message",
    "classify_stripe_outcome",
    "decode_rv_timestamp",
    "decline_message",
    "encode_rv_timestamp",
    "expected_amount_minor",
    "extract_rv_build_fields",
    "intent_id_from_secret",
    "minor_units_from_amount",
    "nested_intent_status",
    "normalize_card",
    "openai_internal_checkout_id",
    "payment_intent_from_confirm",
    "payment_page_settled",
    "processor_from_checkout_url",
    "project_elements_context",
    "public_checkout_id",
    "quote_from_payload",
    "raw_confirm_may_be_blocked",
    "raw_json_text_of_response",
    "rv_timestamp_from_script",
    "scrub_card_secrets",
    "stripe_billing_details",
    "stripe_checkout_id",
    "submission_failure_detail",
    "submission_state",
]
