"""The one owner of environment-variable coercion (text / bool / int / float).

Why this module exists
----------------------
Two copies of the same five-line readers lived side by side: the UPI lane's
``upi_link/env.py`` (``_env_str`` / ``_env_bool`` / ``_env_int`` / ``_float_env``)
and the UPI identity ledger's ``payment/upi_identity_store.py``
(``env_text`` / ``env_flag`` / ``env_number``). The ledger could not import the
first module -- that would put an ``upi_link`` module on the payment kernel's
import path -- so the docstring there said the readers were "kept here so every
moved module imports one owner", i.e. a second owner.

Leaf: imports nothing from ``sms_tool``, so any layer may use it. Callers keep
their own names and wrappers (``upi_link.env._env_bool``,
``payment.upi_identity_store.env_flag``) so patch targets and call sites stay
valid.

Semantics are the union of the two copies and the ``kernel/flags.py`` rule: an
unrecognised value answers ``default`` rather than ``False``, so a default-on
switch cannot flip off because someone wrote a spelling nobody parses.
``env_flag`` also accepts the Chinese spellings the ledger already accepted.
"""

from __future__ import annotations

import os

_TRUTHY = frozenset({"1", "true", "yes", "on", "启用", "开启"})
_FALSY = frozenset({"0", "false", "no", "off", "禁用", "关闭"})


def env_text(name: str, default: str = "") -> str:
    """Read a string env var; empty/unset answers ``default``."""
    value = os.environ.get(name)
    if value is None:
        return default
    value = value.strip()
    return value or default


def env_flag(name: str, default: bool = False) -> bool:
    """Read a boolean env var; unknown spellings answer ``default``."""
    raw = str(os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    if raw in _TRUTHY:
        return True
    if raw in _FALSY:
        return False
    return default


def env_int(name: str, default: int, minimum: int = 1) -> int:
    """Read an int env var, clamped to ``minimum``; anything else answers ``default``."""
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return max(minimum, default)
    try:
        return max(minimum, int(raw))
    except ValueError:
        return max(minimum, default)


def env_float(name: str, default: float, minimum: float = 0.0) -> float:
    """Read a float env var, clamped to ``minimum``; anything else answers ``default``."""
    raw = str(os.environ.get(name) or "").strip()
    if not raw:
        return max(minimum, default)
    try:
        return max(minimum, float(raw))
    except ValueError:
        return max(minimum, default)


__all__ = ["env_flag", "env_float", "env_int", "env_text"]
