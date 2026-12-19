"""Zero-decimal currencies, checkout quotes, and minor-unit amount helpers."""

from __future__ import annotations

from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .native_handles import _NATIVE_QUOTE_FROM_PAYLOAD_STR, _NATIVE_SCALAR_TYPES

# ─── Zero-decimal currencies, checkout quotes, minor-unit amounts ───────────

ZERO_DECIMAL_CURRENCIES: frozenset[str] = frozenset(
    {
        "BIF",
        "CLP",
        "DJF",
        "GNF",
        "JPY",
        "KMF",
        "KRW",
        "MGA",
        "PYG",
        "RWF",
        "UGX",
        "VND",
        "VUV",
        "XAF",
        "XOF",
        "XPF",
    }
)

_MINOR_NAMES = (
    "checkout_amount_minor",
    "amount_total",
    "amount_due",
    "unit_amount",
    "taxInclusive",
    "tax_inclusive",
)


def minor_units_from_amount(amount: Any, currency: str) -> int:
    """Convert a decimal major amount into integer minor currency units."""
    factor = Decimal(1 if str(currency or "").strip().upper() in ZERO_DECIMAL_CURRENCIES else 100)
    try:
        value = Decimal(str(amount)) * factor
    except InvalidOperation as exc:
        raise ValueError("invalid checkout amount") from exc
    if not value.is_finite() or value < 0 or value != value.to_integral_value():
        raise ValueError("checkout amount cannot be represented as exact minor units")
    return int(value)


def _as_minor_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool) or isinstance(value, (dict, list)):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    text = str(value).strip()
    if not text or "." in text or "," in text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _expected_amount_from_object(payload: Mapping[str, Any]) -> int | None:
    summary = payload.get("total_summary")
    if isinstance(summary, Mapping):
        for key in ("due", "amount_due", "total", "amount"):
            found = _as_minor_int(summary.get(key))
            if found is not None:
                return found
    invoice = payload.get("invoice")
    if isinstance(invoice, Mapping):
        for key in ("amount_due", "total", "amount_paid"):
            found = _as_minor_int(invoice.get(key))
            if found is not None:
                return found
    for key in ("amount_total", "amount_due", "checkout_amount_minor"):
        found = _as_minor_int(payload.get(key))
        if found is not None:
            return found
    total = payload.get("total")
    if isinstance(total, Mapping):
        nested = total.get("total")
        if isinstance(nested, Mapping):
            for key in ("minorUnitsAmount", "due"):
                found = _as_minor_int(nested.get(key))
                if found is not None:
                    return found
        for key in ("due", "minorUnitsAmount", "amount", "total"):
            found = _as_minor_int(total.get(key))
            if found is not None:
                return found
    items = payload.get("line_items") or payload.get("lineItems")
    if isinstance(items, list):
        running = 0
        saw = False
        for item in items:
            if not isinstance(item, Mapping):
                continue
            found = _as_minor_int(item.get("amount"))
            if found is None:
                found = _as_minor_int(item.get("amount_total"))
            if found is None:
                continue
            running += found
            saw = True
        if saw:
            return running
    return None


def expected_amount_minor(payload: Any) -> int | None:
    """Extract Stripe/ChatGPT payable minor-unit amount from init/tax/checkout payloads."""
    if not isinstance(payload, dict):
        return None
    for wrapper in (payload, payload.get("checkout_session"), payload.get("session")):
        if not isinstance(wrapper, dict):
            continue
        state = wrapper.get("checkout_state")
        if isinstance(state, dict) and isinstance(state.get("total"), dict):
            total = state["total"]
            bucket = total.get("total") if isinstance(total.get("total"), dict) else total
            if bucket.get("minorUnitsAmount") is not None:
                found = _as_minor_int(bucket["minorUnitsAmount"])
                if found is not None:
                    return found
    snapshot = payload.get("snapshot")
    if isinstance(snapshot, dict):
        snap_total = _as_minor_int(snapshot.get("amount_total"))
        snap_due = _as_minor_int(snapshot.get("due"))
        found = snap_total if (snap_total is not None and (snap_total != 0 or snap_due is None)) else snap_due
        if found is not None:
            return found
    for wrapper in (
        payload,
        payload.get("session"),
        payload.get("checkout_session"),
        payload.get("payment_page"),
    ):
        if isinstance(wrapper, dict):
            found = _expected_amount_from_object(wrapper)
            if found is not None:
                return found
    return None


def _coerce_decimal(value: Any, currency: str, *, minor: bool) -> Decimal | None:
    if value is None or isinstance(value, bool) or isinstance(value, (dict, list)):
        return None
    if isinstance(value, str):
        text = value.replace(",", "").replace(currency, "").strip()
        if not text:
            return None
        try:
            return Decimal(text)
        except InvalidOperation:
            return None
    if isinstance(value, float):
        return Decimal(str(value))
    if isinstance(value, int):
        if minor and currency not in ZERO_DECIMAL_CURRENCIES:
            return (Decimal(value) / Decimal(100)).quantize(Decimal("0.01"))
        return Decimal(value)
    if isinstance(value, Decimal):
        return value
    return None


def _find_named(payload: Any, name: str, *, depth: int) -> Any:
    if depth > 6 or payload is None:
        return None
    if isinstance(payload, dict):
        if name in payload and payload[name] is not None:
            return payload[name]
        for value in payload.values():
            found = _find_named(value, name, depth=depth + 1)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_named(item, name, depth=depth + 1)
            if found is not None:
                return found
    return None


def _find_string(payload: Any, names: tuple[str, ...], *, depth: int) -> str:
    if depth > 6 or payload is None:
        return ""
    if isinstance(payload, dict):
        for key in names:
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        for value in payload.values():
            found = _find_string(value, names, depth=depth + 1)
            if found:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = _find_string(item, names, depth=depth + 1)
            if found:
                return found
    return ""


def _minor_bucket(bucket: Any, currency: str) -> Decimal | None:
    if isinstance(bucket, dict) and bucket.get("minorUnitsAmount") is not None:
        return _coerce_decimal(bucket.get("minorUnitsAmount"), currency, minor=True)
    return None


def _checkout_state_amount(state: dict[str, Any], currency: str) -> Decimal | None:
    total = state.get("total")
    if isinstance(total, dict):
        for key in ("total", "subtotal", "amount"):
            parsed = _minor_bucket(total.get(key), currency)
            if parsed is not None:
                return parsed
        parsed = _coerce_decimal(total.get("minorUnitsAmount"), currency, minor=True)
        if parsed is not None:
            return parsed
    items = state.get("lineItems")
    if isinstance(items, list) and items:
        first = items[0]
        if isinstance(first, dict):
            for key in ("subtotal", "total", "amount"):
                parsed = _minor_bucket(first.get(key), currency)
                if parsed is not None:
                    return parsed
    return None


def _quote_from_payload_str(payload: Any, default_currency: str = "") -> tuple[str | None, str]:
    if _NATIVE_QUOTE_FROM_PAYLOAD_STR is not None and isinstance(default_currency, _NATIVE_SCALAR_TYPES):
        try:
            amount_str, cur = _NATIVE_QUOTE_FROM_PAYLOAD_STR(payload, default_currency)
            return (str(amount_str) if amount_str is not None else None), str(cur)
        except TypeError:
            pass
    currency = (
        (_find_string(payload, ("currency", "currency_code"), depth=0) or str(default_currency or "")).strip().upper()
    )
    if isinstance(payload, dict):
        top = payload.get("amount_total")
        if top is not None:
            parsed = _coerce_decimal(top, currency, minor=True)
            if parsed is not None:
                return str(parsed), currency
        state = payload.get("checkout_state")
        if isinstance(state, dict):
            parsed = _checkout_state_amount(state, currency)
            if parsed is not None:
                return str(parsed), currency
    for name in _MINOR_NAMES:
        found = _find_named(payload, name, depth=0)
        if found is not None:
            parsed = _coerce_decimal(found, currency, minor=True)
            if parsed is not None:
                return str(parsed), currency
    total = _find_named(payload, "total", depth=0)
    if isinstance(total, dict):
        for name in ("taxInclusive", "tax_inclusive", "total", "amount"):
            if name not in total:
                continue
            value = total[name]
            parsed = _coerce_decimal(value, currency, minor=isinstance(value, int))
            if parsed is not None:
                return str(parsed), currency
    for name in ("total_amount", "display_amount", "amount", "total"):
        found = _find_named(payload, name, depth=0)
        if found is None or isinstance(found, (dict, list)):
            continue
        parsed = _coerce_decimal(found, currency, minor=False)
        if parsed is not None:
            return str(parsed), currency
    return None, currency


def quote_from_payload(payload: Any, default_currency: str = "") -> tuple[Decimal | None, str]:
    """Extract ``(Decimal | None, CURRENCY)`` from a ChatGPT/Stripe checkout payload."""
    amount_str, currency = _quote_from_payload_str(payload, default_currency)
    if amount_str is None:
        return None, currency
    try:
        return Decimal(amount_str), currency
    except InvalidOperation:
        return None, currency
