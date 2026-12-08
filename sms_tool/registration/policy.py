"""Shared retry decisions, not shared mutable state across unrelated scopes.

HTTP sessions, stage admission and mailbox cooldowns have different owners.
They share classification and backoff rules without sharing credentials/state.

Classification (``is_terminal_registration_error``) lives in
``error_classification`` and the pure backoff math (``transport_backoff``,
``bounded_cooldown``) lives in ``backoff``, so the transport layer can use them
without importing this policy module.
"""

from dataclasses import dataclass
from typing import Any

from ..kernel.error_classification import (
    SOCKET_RESET_MARKERS as SOCKET_RESET_MARKERS,
    classify_error,
    error_text,
    is_socket_reset_error as is_socket_reset_error,
    is_terminal_registration_error,
    load_native_module,
)
from ..kernel.failure_registry import (
    ADVICE as _ADVICE,
    DEAD_END_MARKERS,
    PASSWORD_CLAIMED_MARKER,
    RETRYABLE_CLASSES as RETRYABLE_CLASSES,
)

_NATIVE_REGISTRATION_POLICY = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.registration_policy", "RUST_ANYTHING_UNIT_REGISTRATION_POLICY"
)
_NATIVE_RETRY_DECISION_FIELDS = getattr(_NATIVE_REGISTRATION_POLICY, "retry_decision_fields", None)
_NATIVE_INPUT_TYPES = (str, dict, type(None), bool, int, float, list)


@dataclass(frozen=True)
class RetryDecision:
    failure_class: str
    attempt_retryable: bool
    future_batch_eligible: bool
    guard_action: str
    dropped: bool
    advice: str = ""

    @property
    def retryable(self) -> bool:
        """Compatibility alias for the historical same-attempt decision."""
        return self.attempt_retryable


def dead_end_reason(value: Any) -> str:
    """Return the matched marker when ``value`` is a permanent dead end."""
    text = str(value or "").casefold()
    for marker in DEAD_END_MARKERS:
        if marker in text:
            return marker
    return ""


def retry_decision_fields(value: Any, failure_class: str = "") -> tuple[str, bool, bool, str, bool, str]:
    """Pure tuple policy worker accelerated by ``sms_kernel_rs.registration_policy``."""
    if (
        _NATIVE_RETRY_DECISION_FIELDS is not None
        and isinstance(value, _NATIVE_INPUT_TYPES)
        and isinstance(failure_class, str)
    ):
        try:
            out = _NATIVE_RETRY_DECISION_FIELDS(value, failure_class)
            return (str(out[0]), bool(out[1]), bool(out[2]), str(out[3]), bool(out[4]), str(out[5]))
        except TypeError:
            pass
    text = error_text(value)
    category = failure_class or classify_error(value)
    terminal = is_terminal_registration_error(value)
    advice = next((value for code, value in _ADVICE.items() if code in text), "")
    password_claimed = PASSWORD_CLAIMED_MARKER in text
    attempt_retryable = category in RETRYABLE_CLASSES and not terminal and not password_claimed

    if password_claimed:
        future_batch_eligible = False
        guard_action = "dead_end"
    elif "email_otp_send_stuck" in text:
        future_batch_eligible = True
        guard_action = "otp_pending"
    elif any(marker in text for marker in DEAD_END_MARKERS if marker != PASSWORD_CLAIMED_MARKER):
        future_batch_eligible = False
        guard_action = "dead_end"
    elif terminal:
        future_batch_eligible = any(
            marker in text
            for marker in (
                "http_429",
                "registration_rate_limit",
                "mailbox_endpoint_unavailable",
            )
        )
        guard_action = "cooldown" if future_batch_eligible else "none"
    elif category in {"network", "auth_state", "rate_limit"}:
        future_batch_eligible = True
        guard_action = "cooldown"
    elif category == "mailbox" and not any(
        marker in text
        for marker in (
            "mailbox_auth_invalid",
            "mailbox_endpoint_unavailable",
            "remail_api_auth_invalid",
        )
    ):
        future_batch_eligible = True
        guard_action = "cooldown"
    else:
        future_batch_eligible = False
        guard_action = "none"

    return (
        category,
        attempt_retryable,
        future_batch_eligible,
        guard_action,
        category == "account",
        advice,
    )


def registration_retry_decision(error, *, failure_class: str = "") -> RetryDecision:
    cls_code, attempt_retryable, future_batch_eligible, guard_action, dropped, advice = retry_decision_fields(
        error, str(failure_class or "")
    )
    return RetryDecision(
        failure_class=cls_code,
        attempt_retryable=attempt_retryable,
        future_batch_eligible=future_batch_eligible,
        guard_action=guard_action,
        dropped=dropped,
        advice=advice,
    )
