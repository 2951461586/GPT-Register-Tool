"""One owner for tolerant scalar coercions.

These three casts were copy-pasted as private helpers into ~30 modules
(``_as_int`` x11, ``_text`` x8, ``_int`` x4, ``_as_float`` x3, and friends),
each with the same body and the same failure contract -- a value read back from
a hand-editable JSON cache or an untrusted probe must degrade to a default, not
abort the run. Duplicating them meant the exception tuple itself could drift
per module. This module is the single definition; callers alias the names they
use (``from ..kernel.coercion import as_int as _as_int``).

Deliberately inward-only: ``kernel`` is the innermost layer, so every lane may
import this without adding a layer violation.
"""

from __future__ import annotations

from typing import Any


def as_int(value: Any, default: int = 0) -> int:
    """``int(value)`` that never raises; malformed values fall back to ``default``."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def as_float(value: Any, default: float = 0.0) -> float:
    """``float(value)`` that never raises; malformed values fall back to ``default``."""
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def as_text(value: Any) -> str:
    """``None`` -> ``""``, everything else ``str(value).strip()``."""
    return "" if value is None else str(value).strip()


__all__ = ["as_float", "as_int", "as_text"]
