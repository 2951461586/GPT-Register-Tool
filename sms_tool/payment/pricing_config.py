"""Per-country official price table (``checkout_pricing_config``).

``GET {backend-anon}/checkout_pricing_config/configs/{CC}`` is **anonymous** and
returns the market's plan prices::

    {"country_code": "JP",
     "currency_config": {
        "plus": {"month": {"amount": 3000, "tax": "inclusive",
                           "psp_override": {"amount": 2728, "tax": "exclusive"}}}}}

``amount`` is what the page shows (inclusive or exclusive per ``tax``);
``psp_override.amount`` is what Stripe actually charges. The payment guard
compares a checkout quote against the PSP amount when present, else the
displayed amount — a quote that does not match the catalog price is a wrong
market/plan or a changed price, and must stop before the card is charged.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from .checkout_contract import CHATGPT_CHECKOUT_PRICING_CONFIG, billing_currency_for
from .protocol_codec.money import minor_units_from_amount
from .protocol_pay_common import ProtocolPaymentError
from .wire import _checkout_get


def normalize_pricing_config(country: str, payload: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """``{plan: {cycle: {"amount", "tax", "psp_amount"}}}`` from one country config."""
    config = payload if isinstance(payload, Mapping) else {}
    currency_config = config.get("currency_config")
    rows: dict[str, dict[str, dict[str, Any]]] = {}
    if not isinstance(currency_config, Mapping):
        return rows
    for plan, cycles in currency_config.items():
        if not isinstance(cycles, Mapping):
            continue
        plan_rows: dict[str, dict[str, Any]] = {}
        for cycle, info in cycles.items():
            if not isinstance(info, Mapping):
                continue
            override = info.get("psp_override")
            override_map: Mapping[str, Any] = override if isinstance(override, Mapping) else {}
            plan_rows[str(cycle)] = {
                "amount": info.get("amount"),
                "tax": str(info.get("tax") or ""),
                "psp_amount": override_map.get("amount"),
            }
        if plan_rows:
            rows[str(plan)] = plan_rows
    return rows


def expected_amount_minor(
    rows: Mapping[str, Mapping[str, Mapping[str, Any]]],
    plan: str,
    cycle: str = "month",
    *,
    country: str = "",
    currency: str = "",
) -> int | None:
    """The expected charge in minor units for ``plan``/``cycle``, or ``None``.

    Prefers ``psp_amount`` (what Stripe charges) over the displayed ``amount``;
    returns ``None`` when the market has no such row so the guard is skipped
    rather than blocking a plan the table does not describe.
    """
    plan_rows = rows.get(str(plan or "").strip().lower())
    if not isinstance(plan_rows, Mapping):
        return None
    row = plan_rows.get(str(cycle or "month").strip().lower())
    if not isinstance(row, Mapping):
        return None
    value = row.get("psp_amount")
    if value is None:
        value = row.get("amount")
    if value is None:
        return None
    code = str(currency or billing_currency_for(str(country or "US").upper()) or "USD").upper()
    try:
        return minor_units_from_amount(value, code)
    except ValueError:
        return None


def fetch_pricing_config(
    country: str,
    *,
    proxy: str = "",
    timeout: int = 20,
    get_fn: Callable[..., Any] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Read and normalize one country's price table (anonymous GET)."""
    code = str(country or "").strip().upper()
    if len(code) != 2 or not code.isalpha():
        raise ProtocolPaymentError(
            "country must be a two-letter code", error_code="invalid_country", error_stage="pricing"
        )
    url = f"{CHATGPT_CHECKOUT_PRICING_CONFIG}/{code}"
    if get_fn is None:
        get_fn = _checkout_get

    try:
        resp = get_fn(url, "", "", proxy, timeout, None)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ProtocolPaymentError(
            f"pricing config transport failed ({type(exc).__name__})",
            error_code="pricing_config_transport_error",
            error_stage="pricing",
            retryable=True,
        ) from exc
    status = int(getattr(resp, "status_code", 0) or 0)
    if status >= 400:
        raise ProtocolPaymentError(
            f"pricing config returned HTTP {status}",
            error_code=f"pricing_config_http_{status}",
            error_stage="pricing",
            retryable=status in {429, 500, 502, 503, 504},
            status_code=status,
        )
    try:
        payload = resp.json()
    except (ValueError, TypeError):
        payload = {}
    return normalize_pricing_config(code, payload)


__all__ = ["expected_amount_minor", "fetch_pricing_config", "normalize_pricing_config"]
