"""Versioned payment-method catalog shared by Python and the desktop app.

The pure-stdlib catalog definitions and loader live in
``sms_tool.kernel.payment_contract`` so ``config/``, ``store/``, and ``proxy/``
can validate methods without importing the payment package. This module
re-exports them and owns the payment-lane offline refusal and consistency gate.
"""

from __future__ import annotations

from ..kernel.payment_contract import (
    CATALOG_SCHEMA as CATALOG_SCHEMA,
    PaymentMethodCatalog as PaymentMethodCatalog,
    PaymentMethodDefinition as PaymentMethodDefinition,
    _COUNTRY_CODE_RE as _COUNTRY_CODE_RE,
    _country_code_tuple as _country_code_tuple,
    catalog_path as catalog_path,
    load_payment_catalog as load_payment_catalog,
    normalize_payment_method as normalize_payment_method,
)

PAYMENT_CATALOG = load_payment_catalog()
PAYMENT_METHODS = PAYMENT_CATALOG.methods


OFFLINE_ERROR_CODE = "payment_method_offline"


def offline_method_error(method: str, *, probe_only: bool = False) -> ValueError | None:
    """Return the refusal for executing a ``release_tier == "offline"`` method.

    Execution is refused before any Checkout create: an offline method's
    extractor cannot finish, so creating a session for it only spends the
    account's create budget.  The read-only capability probe stays allowed
    because it never runs the extractor.
    """
    definition = PAYMENT_METHODS.get(method)
    if definition is None or definition.release_tier != "offline" or probe_only:
        return None
    error = ValueError(f"payment method is offline: {method}")
    error.error_code = OFFLINE_ERROR_CODE  # type: ignore[attr-defined]
    error.error_stage = "validation"  # type: ignore[attr-defined]
    error.retryable = False  # type: ignore[attr-defined]
    return error


def validate_catalog_consistency(*, adapter_methods: set[str] | None = None) -> None:
    """Fail fast when the canonical catalog drifts from executable contracts."""
    from .checkout_contract import PAYMENT_METHOD_PROFILES
    from .flow import FLOW_PROFILES

    errors: list[str] = []
    for key, definition in PAYMENT_CATALOG.methods.items():
        profile = PAYMENT_METHOD_PROFILES.get(key)
        if profile is None:
            errors.append(f"{key}: missing checkout contract profile")
        else:
            if profile.country != definition.country or profile.currency != definition.currency:
                errors.append(f"{key}: catalog country/currency disagrees with checkout contract")
            if definition.stripe_type != profile.stripe_type:
                errors.append(f"{key}: catalog stripe_type disagrees with checkout contract")
        flow = FLOW_PROFILES.get(key)
        if flow is None:
            errors.append(f"{key}: missing payment flow profile")
        elif definition.stages and tuple(definition.stages) != tuple(flow.stages):
            errors.append(f"{key}: catalog stages disagree with payment flow profile")
        if adapter_methods is not None and key not in adapter_methods:
            errors.append(f"{key}: missing registered payment adapter")
    if errors:
        raise ValueError("payment catalog consistency failure: " + "; ".join(errors))
