"""Pure derivation of the desktop account-table fields from a session payload.

Single owner for the fields the desktop grid renders that live only inside
``accounts.raw_json`` (promotion badge, AT-probe verdict, 支付资格 badge,
imported status, PayPal amount, team-trial flags, identity subset).  ``store``
materializes them into ``accounts`` columns on every write (2026-12-20 D10),
and ``desktop/read.py`` both derives them from raw_json on the detail path and
reads the columns back on the list path.

Dependency-free leaf (layer 5): ``store`` (4) and ``desktop`` (1) both import
it inward.  Nothing here touches disk, SQLite or the network.
"""

from __future__ import annotations

import json
from typing import Any, Mapping

from .promotion_states import promotion_marker_is_stale

#: Probe records that can answer "is this account's AT alive?", newest wins.
#: ``account_scan`` / legacy ``token_probe`` / legacy ``scan`` / ``quota``.
_PROBE_SOURCES = (
    (("account_scan", "token_probe"), ("account_scan_updated_at",), ("account_scan", "updated_at"), 4),
    (("token_probe",), ("token_probe", "updated_at"), (), 3),
    (("scan", "token_probe"), ("scan_updated_at",), ("scan", "updated_at"), 2),
    (("quota", "last_result"), ("quota_updated_at",), ("quota", "updated_at"), 1),
)

#: Session keys ``_identity_payload`` is allowed to read (whitelisted).
IDENTITY_SUBSET_KEYS = (
    "identity_context",
    "auth_fingerprint_profile",
    "fingerprint_key",
    "device_id",
    "auth_session_logging_id",
)

#: Columns derived from ``raw_json`` and materialized into ``accounts``.
#: ``team_trial_eligible`` uses ``-1`` as "no team-trial record" so a real
#: ``False`` stays distinguishable from "absent".
DERIVED_COLUMN_NAMES = (
    "promotion_status",
    "promotion_state",
    "promotion_updated_at",
    "at_probe_status_code",
    "at_probe_updated_at",
    "payment_qualification_display",
    "payment_qualification_state",
    "imported_status",
    "paypal_amount",
    "team_trial_eligible",
    "team_trial_state",
    "identity_json",
)


def _nested_value(data: Any, *keys: str) -> Any:
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def numeric_timestamp(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def access_token_probe_latest(data: dict[str, Any]) -> tuple[str, float]:
    """Newest stored AT probe as ``(status_code, updated_at)``, else ``("", 0.0)``."""
    candidates: list[tuple[float, int, str]] = []
    for probe_path, primary_time_path, fallback_time_path, priority in _PROBE_SOURCES:
        probe = _nested_value(data, *probe_path)
        if not isinstance(probe, dict):
            continue
        code = str(probe.get("status_code") or "").strip()
        if not code and str(probe.get("status") or "").strip().lower() == "token_invalid":
            code = "401"
        if not code:
            continue
        timestamp = numeric_timestamp(_nested_value(data, *primary_time_path))
        if not timestamp and fallback_time_path:
            timestamp = numeric_timestamp(_nested_value(data, *fallback_time_path))
        candidates.append((timestamp, priority, code))
    if not candidates:
        return "", 0.0
    timestamp, _priority, code = max(candidates, key=lambda item: (item[0], item[1]))
    return code, timestamp


def access_token_probe_updated_at(data: dict[str, Any]) -> float:
    """Timestamp of the probe ``access_token_probe_latest`` picked."""
    if not isinstance(data, dict):
        return 0.0
    return access_token_probe_latest(data)[1]


def promotion_updated_at(session: dict[str, Any]) -> float:
    """Timestamp of the stored promotion probe record (0 when never stored)."""
    if not isinstance(session, dict):
        return 0.0
    raw: object = session.get("promotion")
    promotion = raw if isinstance(raw, dict) else {}
    return numeric_timestamp(session.get("promotion_updated_at")) or numeric_timestamp(promotion.get("updated_at"))


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def imported_status(session: Any) -> str:
    if not isinstance(session, dict):
        return ""
    imported = []
    for key, label in (("cpa_import", "CPA"), ("sub2api_import", "SUB2")):
        value = session.get(key)
        if isinstance(value, dict) and _truthy(value.get("ok")):
            imported.append(label)
    return "已导入" + "/".join(imported) if imported else ""


def paypal_amount(session: Any) -> str:
    if not isinstance(session, dict) or not isinstance(session.get("paypal"), dict):
        return ""
    paypal = session["paypal"]
    currency = str(paypal.get("currency") or "").strip().upper()
    raw_amount = next(
        (
            str(paypal.get(key) or "").strip()
            for key in ("amount_due", "due", "expected_amount")
            if str(paypal.get(key) or "").strip()
        ),
        "",
    )
    if not raw_amount:
        return ""
    try:
        from decimal import Decimal, InvalidOperation

        display = Decimal(raw_amount) / Decimal("100")
        text = f"{display:.2f}"
    except (InvalidOperation, ValueError):
        text = raw_amount
    return f"{text} {currency}".strip()


def promotion_presentation(session: dict[str, Any]) -> tuple[str, str]:
    """Return promotion-only desktop fields, stripping legacy method suffixes."""
    _raw_promotion: object = session.get("promotion")
    promotion = _raw_promotion if isinstance(_raw_promotion, dict) else {}
    status = str(session.get("promotion_status") or promotion.get("status") or "").strip()
    state = str(session.get("promotion_state") or promotion.get("state") or "").strip()
    status = status.split("｜可支付:", 1)[0].strip()
    return status, state


def payment_qualification_presentation(session: dict[str, Any]) -> tuple[str, str]:
    """Return the 支付资格 badge and its machine state."""
    _raw: object = session.get("payment_qualification")
    qualification = _raw if isinstance(_raw, dict) else {}
    status = str(qualification.get("status") or "").strip()
    state = str(qualification.get("state") or "").strip()
    _last: object = qualification.get("last_conclusive")
    last = _last if isinstance(_last, dict) else {}
    last_status = str(last.get("status") or "").strip()
    if status and state not in {"eligible", "ineligible"} and last_status:
        # A transport failure is not an eligibility verdict; keep the operator
        # oriented with the last conclusive answer.
        return f"{status}（上次：{last_status}）", state
    return status, state


def team_trial_fields(session: dict[str, Any]) -> tuple[bool, bool, str]:
    """Return ``(has_team_trial, eligible, state)`` from ``promotion.last_result``."""
    _raw_promo: object = session.get("promotion")
    _promo_last = _raw_promo.get("last_result") if isinstance(_raw_promo, dict) else None
    has_trial = isinstance(_promo_last, dict) and (
        "team_trial_eligible" in _promo_last or bool(_promo_last.get("team_trial_state"))
    )
    if not has_trial or not isinstance(_promo_last, dict):
        return False, False, ""
    return True, bool(_promo_last.get("team_trial_eligible")), str(_promo_last.get("team_trial_state") or "")


def identity_subset(session: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(session, Mapping):
        return {}
    return {key: session[key] for key in IDENTITY_SUBSET_KEYS if session.get(key) is not None}


def derived_columns(session: Any) -> dict[str, Any]:
    """Materialized ``accounts`` column values for one session payload."""
    data: dict[str, Any] = session if isinstance(session, dict) else {}
    status, state = promotion_presentation(data)
    probe_code, probe_ts = access_token_probe_latest(data)
    promo_ts = promotion_updated_at(data)
    if promotion_marker_is_stale(
        status,
        state,
        probe_code,
        promotion_updated_at=promo_ts,
        at_probe_updated_at=probe_ts,
    ):
        status = ""
        state = ""
    qualification_display, qualification_state = payment_qualification_presentation(data)
    has_trial, trial_eligible, trial_state = team_trial_fields(data)
    subset = identity_subset(data)
    return {
        "promotion_status": status,
        "promotion_state": state,
        "promotion_updated_at": promo_ts,
        "at_probe_status_code": probe_code,
        "at_probe_updated_at": probe_ts,
        "payment_qualification_display": qualification_display,
        "payment_qualification_state": qualification_state,
        "imported_status": imported_status(data),
        "paypal_amount": paypal_amount(data),
        "team_trial_eligible": (1 if trial_eligible else 0) if has_trial else -1,
        "team_trial_state": trial_state,
        "identity_json": json.dumps(subset, ensure_ascii=False, separators=(",", ":")) if subset else "",
    }


def derived_column_values(derived: Mapping[str, Any]) -> tuple[Any, ...]:
    """Values in ``DERIVED_COLUMN_NAMES`` order (for positional SQL params)."""
    return tuple(derived.get(name, "") for name in DERIVED_COLUMN_NAMES)


__all__ = [
    "DERIVED_COLUMN_NAMES",
    "IDENTITY_SUBSET_KEYS",
    "access_token_probe_latest",
    "access_token_probe_updated_at",
    "derived_column_values",
    "derived_columns",
    "identity_subset",
    "imported_status",
    "numeric_timestamp",
    "payment_qualification_presentation",
    "paypal_amount",
    "promotion_presentation",
    "promotion_updated_at",
    "team_trial_fields",
]
