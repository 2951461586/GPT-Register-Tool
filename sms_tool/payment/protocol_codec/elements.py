"""Stripe ``/v1/elements/sessions`` response projection."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .native_handles import _NATIVE_PROJECT_ELEMENTS_CONTEXT

_ELEMENTS_EXPERIMENT_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_STORAGE_STRATEGY_RE = re.compile(r"^[a-z0-9_-]+$")


def _string_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [part for part in value.split() if part]
    if isinstance(value, (list, tuple)):
        out: list[str] = []
        for item in value:
            text = str(item or "").strip()
            if text:
                out.append(text)
        return out
    return []


def _native_or_decoded(payload: Any, raw_json: bool) -> tuple[Any, dict[str, Any] | None]:
    """Decode a raw JSON string when asked, then try the Rust projection.

    Returns ``(payload, projected)``: ``projected`` is not ``None`` when the
    native unit answered and the caller can return immediately.
    """
    if raw_json and isinstance(payload, str):
        if _NATIVE_PROJECT_ELEMENTS_CONTEXT is not None:
            return payload, _NATIVE_PROJECT_ELEMENTS_CONTEXT(payload)
        try:
            decoded = json.loads(payload)
        except ValueError:
            decoded = {}
        payload = decoded if isinstance(decoded, Mapping) else {}
    if _NATIVE_PROJECT_ELEMENTS_CONTEXT is not None:
        if not isinstance(payload, Mapping):
            return payload, _NATIVE_PROJECT_ELEMENTS_CONTEXT(None)
        raw_payload = dict(payload) if not isinstance(payload, dict) else payload
        try:
            return payload, _NATIVE_PROJECT_ELEMENTS_CONTEXT(raw_payload)
        except TypeError:
            pass
    return payload, None


def _elements_customer_id(raw_customer: Any) -> str:
    """``customer`` may be a ``cus_`` string, a mapping, or a nested session."""
    if isinstance(raw_customer, str) and raw_customer.strip().startswith("cus_"):
        return raw_customer.strip()
    if not isinstance(raw_customer, Mapping):
        return ""
    candidate = str(raw_customer.get("id") or "").strip()
    if not candidate.startswith("cus_"):
        session_obj = raw_customer.get("customer_session")
        if isinstance(session_obj, Mapping):
            nested = session_obj.get("customer")
            if isinstance(nested, str):
                candidate = nested.strip()
            elif isinstance(nested, Mapping):
                candidate = str(nested.get("id") or "").strip()
    return candidate if candidate.startswith("cus_") else ""


def _elements_experiment_assignments(data: Mapping[str, Any]) -> dict[str, str]:
    assignments: dict[str, str] = {}
    experiments = data.get("experiments_data")
    if not isinstance(experiments, Mapping):
        return assignments
    raw_assignments = experiments.get("experiment_assignments")
    if not isinstance(raw_assignments, Mapping):
        return assignments
    for key, val in raw_assignments.items():
        name = str(key or "").strip()
        if isinstance(val, str) and _ELEMENTS_EXPERIMENT_KEY_RE.fullmatch(name):
            assignments[name] = val.strip()
    return assignments


def _elements_payment_methods(data: Mapping[str, Any]) -> list[str]:
    methods = _string_list(data.get("ordered_payment_method_types_and_wallets"))
    if not methods:
        specs = data.get("payment_method_specs")
        if isinstance(specs, list):
            for item in specs:
                if isinstance(item, Mapping):
                    mtype = str(item.get("type") or "").strip()
                    if mtype:
                        methods.append(mtype)
    return list(dict.fromkeys(methods))


def _elements_storage_strategies(data: Mapping[str, Any]) -> list[str]:
    raw_strategies = data.get("browser_storage_strategies")
    if raw_strategies is None and isinstance(data.get("link_settings"), Mapping):
        raw_strategies = data["link_settings"].get("browser_storage_strategies")
    return list(dict.fromkeys(s for s in _string_list(raw_strategies) if _STORAGE_STRATEGY_RE.fullmatch(s)))


def _elements_passive_captcha(data: Mapping[str, Any]) -> tuple[str, bool]:
    passive = data.get("passive_captcha")
    passive_map = passive if isinstance(passive, Mapping) else {}
    site_key = str(passive_map.get("site_key") or passive_map.get("sitekey") or "").strip()
    rqdata_present = bool(str(passive_map.get("rqdata") or "").strip())
    return site_key, rqdata_present


def project_elements_context(payload: Any, *, raw_json: bool = False, include_rqdata: bool = False) -> dict[str, Any]:
    """Project a Stripe ``/v1/elements/sessions`` JSON response into a sanitized context.

    Pure and total: never raises on partial payloads and never exposes raw
    ``passive_captcha.rqdata`` unless the caller asks for it (``include_rqdata``,
    used only on the solver path -- the value is an enterprise hCaptcha payload,
    not a credential, but it is large and per-session so it stays out of results).
    """
    if include_rqdata:
        # The native projection drops rqdata by contract, so ask for it here.
        if raw_json and isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        projected = None
    else:
        payload, projected = _native_or_decoded(payload, raw_json)
    if projected is not None:
        return projected
    data: Mapping[str, Any] = payload if isinstance(payload, Mapping) else {}
    session_id = str(data.get("session_id") or "").strip()
    site_key, rqdata_present = _elements_passive_captcha(data)
    out = {
        "session_id": session_id,
        "config_id": str(data.get("config_id") or "").strip(),
        "customer_id": _elements_customer_id(data.get("customer")),
        "object_id": str(data.get("id") or session_id).strip(),
        "object_kind": str(data.get("object") or "elements_session").strip(),
        "object_type": str(data.get("type") or "").strip(),
        "livemode": bool(data.get("livemode")),
        "merchant_id": str(data.get("merchant_id") or "").strip(),
        "merchant_country": str(data.get("merchant_country") or "").strip().upper(),
        "merchant_currency": str(data.get("merchant_currency") or "").strip().lower(),
        "experiment_assignments": _elements_experiment_assignments(data),
        "payment_method_types": _elements_payment_methods(data),
        "browser_storage_strategies": _elements_storage_strategies(data),
        "passive_captcha_present": bool(site_key or rqdata_present),
        "passive_captcha_site_key": site_key,
        "passive_captcha_rqdata_present": rqdata_present,
    }
    if include_rqdata:
        passive = data.get("passive_captcha")
        passive_map = passive if isinstance(passive, Mapping) else {}
        out["passive_captcha_rqdata"] = str(passive_map.get("rqdata") or "").strip()
    return out
