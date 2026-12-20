"""Shared result vocabulary for the payment capability probes.

Split out of ``payment/capability.py`` (2026-12-20 deep scan D2) so the
PayPal-specific probe module (``capability_paypal``) can import the error
class and result contracts without importing the dispatcher (which would be an
outward edge in the layer map).
"""

from __future__ import annotations

import re
from typing import Any

from ..kernel.native_loader import load_native_module
from .errors import error_code_of, error_stage_of, retryable_flag

_NATIVE_PAYMENT_CAPABILITY_PARSE = load_native_module(
    "sms-payment-rs",
    "sms_payment_rs.payment_capability_parse",
    "RUST_ANYTHING_UNIT_PAYMENT_CAPABILITY_PARSE",
)
_NATIVE_REDACT_CAPABILITY_ERROR = getattr(_NATIVE_PAYMENT_CAPABILITY_PARSE, "_redact_capability_error", None)


class CapabilityProbeError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        error_code: str,
        error_stage: str,
        retryable: bool,
        status: str = "failed",
        http_status: int = 0,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.error_stage = error_stage
        self.retryable = retryable
        self.status = status
        self.http_status = http_status


def capability_probe_failure(
    payment_method: Any,
    exc: BaseException,
    *,
    error_stage: str = "capability_probe",
    default_error_code: str = "payment_method_capability_probe_failed",
) -> dict[str, Any]:
    """Return the probe contract for a failure that never created a Checkout.

    The probe result shape is owned here, so the route-planning arm of
    :func:`sms_tool.pay_link.core.probe_payment_method` and the PayPal fallback
    cannot drift into two shapes. ``status`` follows the retry flag: a
    retryable failure is ``unknown`` (nothing was learned about the method), a
    non-retryable one is ``failed``.

    ``retryable`` defaults to **False** because the callers are validation and
    proxy-setup failures: an unsupported method or an unavailable pool is not
    fixed by retrying the same request.
    """
    method = str(payment_method or "").strip().lower()
    error_code = error_code_of(exc, default_error_code)
    stage = error_stage_of(exc, error_stage)
    retryable = retryable_flag(exc, False)
    return {
        "ok": False,
        "operation": "payment_method_capability_probe",
        "payment_method": method,
        "status": "unknown" if retryable else "failed",
        "classification": "unknown",
        "decision": error_code,
        "eligible": None,
        "method_available": None,
        "conclusive": False,
        "error": _safe_error(exc),
        "error_code": error_code,
        "error_stage": stage,
        "retryable": retryable,
    }


def _redact_capability_error(text: Any) -> str:
    if _NATIVE_REDACT_CAPABILITY_ERROR is not None and isinstance(text, (str, type(None))):
        return str(_NATIVE_REDACT_CAPABILITY_ERROR(text))
    cleaned = str(text or "")
    cleaned = re.sub(r"(?i)((?:https?|socks5h?|socks4a?)://)[^/@\s]+:[^/@\s]+@", r"\1***:***@", cleaned)
    cleaned = re.sub(r"(?i)bearer\s+[A-Za-z0-9._~+/-]+", "Bearer [REDACTED]", cleaned)
    return cleaned[:500]


def _safe_error(exc: BaseException) -> str:
    return _redact_capability_error(str(exc or type(exc).__name__))
