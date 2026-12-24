"""UPI progress emitter + env helpers (delegates to ``kernel.env_values``).

``_emit`` writes one operator-visible progress line to stderr through
``safe_print`` (the sanitising/mirroring seam) instead of a bare ``print``.
The ``_env_*`` readers keep their names for the package facade but the
implementation lives once in :mod:`sms_tool.kernel.env_values`.
"""

from __future__ import annotations

import sys
from typing import Any

from ..kernel import env_values
from ..observability.operator_output import safe_print


def _emit(step: str, msg: str, **kw: Any) -> None:
    """Top-level progress/error sink (stderr; sanitised and mirrored)."""
    del kw
    safe_print(f"[{step}] {msg}", file=sys.stderr)


def _env_bool(name: str, default: bool = False) -> bool:
    return env_values.env_flag(name, default)


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    return env_values.env_int(name, default, minimum)


def _env_str(name: str, default: str = "") -> str:
    return env_values.env_text(name, default)


def _float_env(name: str, default: float, minimum: float = 0.0) -> float:
    """解析浮点环境变量。非法值 / 空值回落到默认值，并夹到下界。"""
    return env_values.env_float(name, default, minimum)
