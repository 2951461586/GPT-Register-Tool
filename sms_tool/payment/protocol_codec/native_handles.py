"""Shared ``rust-anything`` native handles for the protocol codec package."""

from __future__ import annotations

from ...kernel.native_loader import NATIVE_SCALAR_TYPES, load_native_module

_NATIVE_SCALAR_TYPES = NATIVE_SCALAR_TYPES

_NATIVE_PROTOCOL_PAYMENT = load_native_module(
    "sms-payment-rs", "sms_payment_rs.protocol_payment", "RUST_ANYTHING_UNIT_PROTOCOL_PAYMENT"
)
_NATIVE_ENCODE_RV_TIMESTAMP = getattr(_NATIVE_PROTOCOL_PAYMENT, "encode_rv_timestamp", None)
_NATIVE_DECODE_RV_TIMESTAMP_DICT = getattr(_NATIVE_PROTOCOL_PAYMENT, "_decode_rv_timestamp_dict", None)
_NATIVE_EXTRACT_RV_BUILD_FIELDS_DICT = getattr(_NATIVE_PROTOCOL_PAYMENT, "_extract_rv_build_fields_dict", None)
_NATIVE_RV_TIMESTAMP_FROM_SCRIPT = getattr(_NATIVE_PROTOCOL_PAYMENT, "rv_timestamp_from_script", None)
_NATIVE_QUOTE_FROM_PAYLOAD_STR = getattr(_NATIVE_PROTOCOL_PAYMENT, "_quote_from_payload_str", None)
_NATIVE_NORMALIZE_CARD = getattr(_NATIVE_PROTOCOL_PAYMENT, "normalize_card", None)
_NATIVE_PAYMENT_INTENT_FROM_CONFIRM = getattr(_NATIVE_PROTOCOL_PAYMENT, "payment_intent_from_confirm", None)
_NATIVE_PROJECT_ELEMENTS_CONTEXT = getattr(_NATIVE_PROTOCOL_PAYMENT, "project_elements_context", None)
