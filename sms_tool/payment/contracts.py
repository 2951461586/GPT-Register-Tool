"""Typed result contracts and retry gates for protocol-payment operations."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Mapping

from ..kernel.payment_contract import (
    PaymentError as PaymentError,
    PaymentResult as PaymentResult,
    PaymentResultDict as PaymentResultDict,
    PaymentTerminalState as PaymentTerminalState,
    StageOutcome as StageOutcome,
    _as_bool as _as_bool,
    as_bool as as_bool,
)


@dataclass(frozen=True)
class PaymentRequest:
    payment_method: str
    access_token: str = field(repr=False)
    proxy: Any = None
    auth_context: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    runtime_config: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), repr=False)
    options: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}), repr=False)

    @classmethod
    def create(
        cls,
        *,
        payment_method: str,
        access_token: str,
        proxy: Any = None,
        auth_context: Mapping[str, Any] | None = None,
        runtime_config: Mapping[str, Any] | None = None,
        options: Mapping[str, Any] | None = None,
    ) -> "PaymentRequest":
        return cls(
            payment_method=str(payment_method or ""),
            access_token=str(access_token or ""),
            proxy=proxy,
            auth_context=MappingProxyType(dict(auth_context or {})),
            runtime_config=MappingProxyType(dict(runtime_config or {})),
            options=MappingProxyType(dict(options or {})),
        )


def payment_retry_allowed(result: Mapping[str, Any] | None) -> bool:
    """Return true only for an explicitly retryable pre-side-effect failure."""
    contract = PaymentResult.from_mapping(result)
    return not contract.ok and contract.error.retryable


def payment_history_metadata(value: Any) -> Any:
    """Replace persisted payment artifacts with presence-only metadata."""
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for raw_key, item in value.items():
            key = str(raw_key)
            lowered = key.lower()
            is_artifact_value = item is None or isinstance(item, str)
            is_url = is_artifact_value and (lowered == "url" or lowered.endswith("_url"))
            is_qr_artifact = is_artifact_value and lowered in {"qr_data", "qr_path"}
            if is_url or is_qr_artifact:
                output[f"{key}_present"] = bool(str(item or "").strip())
            else:
                output[key] = payment_history_metadata(item)
        return output
    if isinstance(value, (list, tuple)):
        return [payment_history_metadata(item) for item in value]
    return value
