"""Card validation & secret scrubbing."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .native_handles import _NATIVE_NORMALIZE_CARD

# ─── Card validation & secret scrubbing ─────────────────────────────────────

_CARD_SECRET_KEYS = ("number", "cvc", "exp_month", "exp_year")


def normalize_card(card: Mapping[str, Any] | None) -> dict[str, str]:
    """Validate card fields strictly; error messages never echo PAN or CVC."""
    if not isinstance(card, Mapping):
        raise ValueError("missing card payload")
    if _NATIVE_NORMALIZE_CARD is not None:
        raw_card = dict(card) if not isinstance(card, dict) else card
        try:
            return _NATIVE_NORMALIZE_CARD(raw_card)
        except TypeError:
            pass
    number = str(card.get("number") or "").replace(" ", "").replace("-", "")
    cvc = str(card.get("cvc") or "").strip()
    month = str(card.get("exp_month") or "").strip()
    year = str(card.get("exp_year") or "").strip()
    if not number.isascii() or not number.isdigit() or not 12 <= len(number) <= 19:
        raise ValueError("invalid card number format")
    if not cvc.isascii() or not cvc.isdigit() or not 3 <= len(cvc) <= 4:
        raise ValueError("invalid card CVC format")
    if not month.isascii() or not month.isdigit() or not 1 <= int(month) <= 12:
        raise ValueError("invalid card expiry month")
    if not year.isascii() or not year.isdigit() or len(year) not in (2, 4):
        raise ValueError("invalid card expiry year")
    if len(year) == 2:
        year = "20" + year
    return {"number": number, "cvc": cvc, "exp_month": str(int(month)), "exp_year": year}


def scrub_card_secrets(message: Any, card: Mapping[str, Any] | None = None) -> str:
    """Remove any card secret substrings from an upstream message before logging."""
    text = str(message or "")
    if isinstance(card, Mapping):
        for key in _CARD_SECRET_KEYS:
            val = str(card.get(key) or "")
            if len(val) >= 3 and val in text:
                text = text.replace(val, "[REDACTED]")
    return text[:400]
