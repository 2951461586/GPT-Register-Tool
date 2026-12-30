"""Explicit proxy lanes for registration, protocol work, and account health.

Registration and post-registration account checks have different failure
profiles.  In particular, reusing a stale registration exit for repeated
quota/promotion probes can invalidate a freshly-created account.  This module
keeps lane selection in one small, testable boundary.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit

from ..kernel.native_loader import load_native_module
from ..kernel.payment_contract import PAYMENT_LEGACY_POOL_KEYS, PaymentStage, method_payment_config
from .entry import (
    USER_SID_RE,
    _ROLA_SID_RE,
    infer_region,
    normalize_proxy_url,
    normalize_proxy_url_batch,
    parse_proxy_list,
    rebuild_proxy_credentials,
)

_KOOKEEY_PASSWORD_RE = re.compile(r"^(?P<base>.+?)-(?P<cc>[A-Za-z]{2})-(?P<sid>[A-Za-z0-9]+)-(?P<ttl>\d+[smhd])$")

_NATIVE_PROXY_ROUTING = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.proxy_routing", "RUST_ANYTHING_UNIT_PROXY_ROUTING"
)
_NATIVE_PARSE_LANE_PROXY_POOL = getattr(_NATIVE_PROXY_ROUTING, "parse_lane_proxy_pool", None)
_NATIVE_CANONICAL_LANE_POOL = getattr(_NATIVE_PROXY_ROUTING, "canonical_lane_pool", None)
_NATIVE_CANONICAL_PAYMENT_POOLS = getattr(_NATIVE_PROXY_ROUTING, "canonical_payment_pools", None)
_NATIVE_PROXY_POOL_FOR = getattr(_NATIVE_PROXY_ROUTING, "proxy_pool_for", None)
_NATIVE_LEGACY_MAILBOX_PROXY_CANDIDATES = getattr(_NATIVE_PROXY_ROUTING, "legacy_mailbox_proxy_candidates", None)


def parse_lane_proxy_pool(value: Any) -> list[str]:
    if _NATIVE_PARSE_LANE_PROXY_POOL is not None:
        native_value: Any = value
        if isinstance(value, tuple):
            native_value = list(value)
        if isinstance(native_value, (str, list)):
            try:
                return list(_NATIVE_PARSE_LANE_PROXY_POOL(native_value))
            except TypeError:
                pass
    if isinstance(value, str):
        values = re.split(r"[\r\n,;]+", value)
    elif isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        values = list(value)
    else:
        values = []
    return normalize_proxy_url_batch(values)


def _section(config: Mapping[str, Any] | None, name: str) -> Mapping[str, Any]:
    value = config.get(name) if isinstance(config, Mapping) else None
    return value if isinstance(value, Mapping) else {}


def canonical_lane_pool(config: Mapping[str, Any] | None, lane: str) -> list[str] | None:
    """Read ``proxy.lanes.<lane>`` -- the optional single declaration point.

    Returns ``None`` when the canonical section is absent (or empty), which is
    the default: every resolver then keeps using its legacy keys unchanged.
    Accepts either a bare list or ``{"pool"|"proxies"|"default": [...]}``.
    """
    if (
        _NATIVE_CANONICAL_LANE_POOL is not None
        and (config is None or isinstance(config, dict))
        and isinstance(lane, str)
    ):
        try:
            return _NATIVE_CANONICAL_LANE_POOL(config, lane)
        except TypeError:
            pass
    lanes = _section(_section(config, "proxy"), "lanes")
    entry = lanes.get(lane)
    if entry is None:
        return None
    if isinstance(entry, Mapping):
        values = entry.get("pool") or entry.get("proxies") or entry.get("default")
    else:
        values = entry
    return parse_lane_proxy_pool(values) or None


def canonical_payment_pools(config: Mapping[str, Any] | None) -> dict[str, list[str]] | None:
    """Read ``proxy.lanes.payment`` -- region pools plus an optional default.

    Shape: ``{"pools": {"US": [...], "JP": [...]}, "default": [...]}``; a bare
    list is accepted as the default pool.  Returns ``None`` when absent.
    """
    if _NATIVE_CANONICAL_PAYMENT_POOLS is not None and (config is None or isinstance(config, dict)):
        try:
            return _NATIVE_CANONICAL_PAYMENT_POOLS(config)
        except TypeError:
            pass
    lanes = _section(_section(config, "proxy"), "lanes")
    entry = lanes.get("payment")
    if entry is None:
        return None
    if not isinstance(entry, Mapping):
        pool = parse_lane_proxy_pool(entry)
        return {"default": pool} if pool else None
    result: dict[str, list[str]] = {}
    named = entry.get("pools")
    if isinstance(named, Mapping):
        for name, values in named.items():
            pool = parse_lane_proxy_pool(values)
            if pool:
                result[str(name)] = pool
    default = parse_lane_proxy_pool(entry.get("default") or entry.get("pool"))
    if default:
        result["default"] = default
    return result or None


#: Per-lane key aliases, in lookup order. ``health_proxies`` wins over ``proxy``.
_LANE_POOL_ALIASES: dict[str, tuple[str, ...]] = {
    "browser_registration": ("browser_pool", "browser_registration_pool"),
    "protocol_registration": ("protocol_pool", "protocol_registration_pool"),
    "liveness": ("liveness_pool", "quota_pool", "liveness"),
    "relogin": ("relogin_pool", "relogin", "liveness_pool", "liveness"),
    "promotion": ("promotion_pool", "promotion"),
    "health_browser": ("browser_pool", "browser", "browser_verification_pool"),
}


def _declared_lane_pool(config: Mapping[str, Any] | None, lane: str) -> list[str]:
    """The pool ``lane`` declares under its own keys, with no fallback chain."""
    canonical = canonical_lane_pool(config, lane)
    if canonical:
        return canonical
    proxy = _section(config, "proxy")
    health_proxies = _section(_section(config, "account_health"), "proxies")
    for key in _LANE_POOL_ALIASES.get(lane, (lane,)):
        values = parse_lane_proxy_pool(health_proxies.get(key))
        if values:
            return values
        values = parse_lane_proxy_pool(proxy.get(key))
        if values:
            return values
    return []


def proxy_pool_for(config: Mapping[str, Any] | None, lane: str) -> list[str]:
    """Return only the pool owned by ``lane``.

    The compatibility fallbacks are intentionally one-way: browser/protocol
    registration own their corresponding pools, while health operations use
    the registration pool as a legacy fallback. Persisted accounts can further
    restore their exact registration affinity in ``select_operation_proxy``.
    """
    if _NATIVE_PROXY_POOL_FOR is not None and (config is None or isinstance(config, dict)) and isinstance(lane, str):
        try:
            return list(_NATIVE_PROXY_POOL_FOR(config, lane))
        except TypeError:
            pass
    declared = _declared_lane_pool(config, lane)
    if declared:
        return declared
    proxy = _section(config, "proxy")
    health = _section(config, "account_health")

    if lane == "browser_registration":
        values = parse_lane_proxy_pool(proxy.get("registration"))
        values.extend(item for item in parse_lane_proxy_pool(proxy.get("pool")) if item not in values)
        return values or parse_lane_proxy_pool(proxy.get("default"))
    if lane == "protocol_registration":
        values = parse_lane_proxy_pool(proxy.get("protocol")) or parse_lane_proxy_pool(proxy.get("registration"))
        values.extend(item for item in parse_lane_proxy_pool(proxy.get("pool")) if item not in values)
        return values or parse_lane_proxy_pool(proxy.get("default"))
    if lane in {"liveness", "relogin", "promotion", "health_browser"}:
        values = parse_lane_proxy_pool(health.get("proxy_pool"))
        if values:
            return values
        # Operator decision 2026-08-29: drop the separate 127.0.0.1:7897 lane
        # so post-registration checks reuse the signup egress. Fall back to the
        # registration pool; the isolated-health-lane behaviour is kept only if
        # an explicit health/account_health proxy list is configured.
        values = parse_lane_proxy_pool(proxy.get("health"))
        if values:
            return values
        if lane != "health_browser":
            # The protocol-registration lane owns the signup egress the health
            # lanes reuse (operator decision 2026-08-29). Reading its declared
            # pool here keeps liveness_pool / promotion_pool from restating the
            # same list a third time (2026-12-30: three keys, one value).
            shared = _declared_lane_pool(config, "protocol_registration")
            if shared:
                return shared
        # Keep the registration endpoint first for deterministic affinity, but
        # include the complete configured pool. Previously the scalar
        # ``proxy.registration`` short-circuited this fallback and silently
        # collapsed all health probes onto one exit, making transient TLS
        # failures look like account failures.
        values = parse_lane_proxy_pool(proxy.get("registration"))
        for item in parse_lane_proxy_pool(proxy.get("pool")):
            if item not in values:
                values.append(item)
        return values or parse_lane_proxy_pool(proxy.get("default"))
    return []


def _use_registration_affinity(config: Mapping[str, Any] | None) -> bool:
    """Read ``account_health.use_registration_affinity`` (default false).

    When enabled, health/promotion probes restore the account's saved
    registration proxy instead of the dedicated health lane, so the probe
    exit matches the signup exit.  Opt-in only: the default keeps the
    isolated health lane that avoids stale signup exits.
    """
    health = _section(config, "account_health")
    value = health.get("use_registration_affinity", False)
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


@dataclass(frozen=True)
class OperationProxyCandidate:
    """One ordered egress candidate and its non-sensitive provenance."""

    proxy: str
    source: str


def _browser302_requires_affinity(account: Mapping[str, Any] | None) -> bool:
    """Cloud Browser302 sessions are bound to a per-account sticky exit IP."""
    if not isinstance(account, Mapping):
        return False
    identity = account.get("identity_context")
    browser_identity = identity.get("browser_identity") if isinstance(identity, Mapping) else None
    driver = str(browser_identity.get("driver") or "").strip().lower() if isinstance(browser_identity, Mapping) else ""
    return driver == "browser302"


def _saved_registration_proxy(
    account: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None,
) -> str:
    affinity_enabled = _use_registration_affinity(config) or _browser302_requires_affinity(account)
    if not (affinity_enabled and isinstance(account, Mapping) and account.get("identity_context")):
        return ""
    return normalize_proxy_url(resolve_affinity_proxy(account, config=config) or "") or ""


def operation_proxy_candidates(
    account: Mapping[str, Any] | None,
    *,
    operation: str,
    explicit: str | Sequence[str] | None = None,
    pool: Any = None,
    config: Mapping[str, Any] | None = None,
) -> tuple[OperationProxyCandidate, ...]:
    """Resolve the complete operation egress order.

    Precedence is explicit command input, saved registration affinity when the
    operator enables it, then the operation pool (including its documented
    one-way compatibility fallback).  The source label is safe to persist in
    diagnostics; proxy credentials are not.

    ``explicit`` accepts a pool as well as a scalar, and that is load-bearing:
    a *dedicated* egress (the payment-qualification pool) is passed as
    ``explicit`` precisely so it outranks the desktop's registration proxy,
    which every desktop-launched command also sends as ``explicit``.  Ordering
    here is the only place that decision is made -- callers must not re-sort.
    """
    ordered: list[OperationProxyCandidate] = []

    def append(values: Sequence[str], source: str) -> None:
        existing = {item.proxy for item in ordered}
        for value in values:
            normalized = normalize_proxy_url(str(value or "").strip())
            if normalized and normalized not in existing:
                ordered.append(OperationProxyCandidate(normalized, source))
                existing.add(normalized)

    append(parse_lane_proxy_pool(explicit), "explicit")
    saved = _saved_registration_proxy(account, config)
    if saved:
        append([saved], "registration_affinity")

    configured = parse_lane_proxy_pool(pool) if pool is not None else proxy_pool_for(config, operation)
    # When affinity is disabled, avoid immediately reusing the registration
    # endpoint if the operation pool contains a clean alternative. Explicit
    # input and enabled affinity have already been placed ahead of this pool
    # and are never filtered.
    if configured and isinstance(account, Mapping) and account.get("identity_context") and not saved:
        affinity = (account.get("identity_context") or {}).get("proxy_affinity")
        reg_host = str((affinity or {}).get("host") or "").strip().lower()
        try:
            reg_port = int((affinity or {}).get("port") or 0)
        except (TypeError, ValueError):
            reg_port = 0
        alternatives = []
        if reg_host and len(configured) > 1:
            for candidate in configured:
                parsed = urlsplit(candidate)
                try:
                    candidate_port = int(parsed.port or 0)
                except (TypeError, ValueError):
                    candidate_port = 0
                if parsed.hostname and parsed.hostname.lower() == reg_host and candidate_port == reg_port:
                    continue
                alternatives.append(candidate)
        if alternatives:
            configured = alternatives
    if len(configured) > 1:
        seed = str((account or {}).get("email") or operation)
        start = int(hashlib.sha256(seed.encode("utf-8")).hexdigest()[:8], 16) % len(configured)
        configured = configured[start:] + configured[:start]
    append(configured, "operation_pool")
    return tuple(ordered)


def select_operation_proxy_candidate(
    account: Mapping[str, Any] | None,
    *,
    operation: str,
    explicit: str | Sequence[str] | None = None,
    pool: Any = None,
    config: Mapping[str, Any] | None = None,
) -> OperationProxyCandidate | None:
    candidates = operation_proxy_candidates(
        account,
        operation=operation,
        explicit=explicit,
        pool=pool,
        config=config,
    )
    return candidates[0] if candidates else None


def select_operation_proxy(
    account: Mapping[str, Any] | None,
    *,
    operation: str,
    explicit: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> str | None:
    """Choose the first candidate from the canonical operation proxy order.

    The deterministic spread inside a pool already happened in
    :func:`operation_proxy_candidates` (the pool is rotated by
    ``sha256(account email or operation)``). Rotating a *second* time here
    applied the same hash to the rotated list — ``2h mod n`` — which is not a
    bijection when ``n`` is even: measured 2026-10-26, a four-entry pool only
    ever reached two entries and a six-entry pool three, so half the egress
    addresses took double the traffic while this function also disagreed with
    :func:`select_operation_proxy_candidate` on the same account. One rotation,
    one answer.
    """
    selected = select_operation_proxy_candidate(
        account,
        operation=operation,
        explicit=explicit,
        config=config,
    )
    if selected is None:
        return None
    # ``candidates[0]`` is the head of the highest-precedence source, so explicit
    # input and enabled registration affinity still win — they are placed first
    # by ``operation_proxy_candidates`` and have a single member.
    return selected.proxy


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def proxy_affinity(proxy: str | None, *, pool_index: int) -> dict[str, Any]:
    normalized = normalize_proxy_url(proxy or "")
    if not normalized:
        return {}
    parsed = urlsplit(normalized)
    session_kind, session_id = _session_parts(parsed)
    return {
        "pool_index": int(pool_index) if int(pool_index) >= 0 else -1,
        "scheme": str(parsed.scheme or "http").lower(),
        "host": str(parsed.hostname or "").lower(),
        "port": int(parsed.port or 0),
        "country": infer_region(normalized),
        "session_kind": session_kind,
        "session_id": session_id,
    }


def _configured_affinity_base(
    affinity: Mapping[str, Any],
    config: Mapping[str, Any] | None,
) -> str:
    proxy_cfg = _section(config, "proxy")
    configured = proxy_cfg.get("pool") or []
    if isinstance(configured, str):
        configured = [
            item.strip() for item in configured.replace(";", "\n").replace(",", "\n").splitlines() if item.strip()
        ]
    candidates = list(configured) if isinstance(configured, (list, tuple)) else []
    for key in ("registration", "default"):
        if proxy_cfg.get(key):
            candidates.append(proxy_cfg[key])

    index = _as_int(affinity.get("pool_index"), -1)
    if 0 <= index < len(candidates):
        candidate = normalize_proxy_url(candidates[index])
        if _endpoint_matches(candidate, affinity):
            return candidate
    for raw in candidates:
        candidate = normalize_proxy_url(raw)
        if _endpoint_matches(candidate, affinity):
            return candidate
    return ""


def _endpoint_matches(proxy: str, affinity: Mapping[str, Any]) -> bool:
    if not proxy:
        return False
    parsed = urlsplit(proxy)
    return (
        str(parsed.scheme or "http").lower() == str(affinity.get("scheme") or "http").lower()
        and str(parsed.hostname or "").lower() == str(affinity.get("host") or "").lower()
        and int(parsed.port or 0) == _as_int(affinity.get("port"), 0)
    )


def _session_parts(parsed: Any) -> tuple[str, str]:
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    match = USER_SID_RE.search(username)
    if match:
        return "username_sid", match.group(0)
    match = _ROLA_SID_RE.search(username)
    if match:
        return "rola_sid", match.group(0)
    match = _KOOKEEY_PASSWORD_RE.match(password)
    if match:
        return "password_sid", match.group("sid")
    return "", ""


def _restore_session(base_proxy: str, affinity: Mapping[str, Any]) -> str:
    if not base_proxy:
        return ""
    session_id = str(affinity.get("session_id") or "").strip()
    session_kind = str(affinity.get("session_kind") or "").strip()
    if not session_id or not session_kind:
        return base_proxy
    parsed = urlsplit(base_proxy)
    username = unquote(parsed.username or "")
    password = unquote(parsed.password or "")
    if session_kind == "username_sid":
        username, count = USER_SID_RE.subn(session_id, username, count=1)
        return rebuild_proxy_credentials(parsed, username, password) if count else ""
    if session_kind == "rola_sid":
        username, count = _ROLA_SID_RE.subn(session_id, username, count=1)
        return rebuild_proxy_credentials(parsed, username, password) if count else ""
    if session_kind == "password_sid":
        match = _KOOKEEY_PASSWORD_RE.match(password)
        if not match:
            return ""
        password = f"{match.group('base')}-{match.group('cc')}-{session_id}-{match.group('ttl')}"
        return rebuild_proxy_credentials(parsed, username, password)
    return ""


def resolve_affinity_proxy(
    account: Mapping[str, Any] | None,
    *,
    fallback_proxy: str | None = None,
    config: Mapping[str, Any] | None = None,
) -> str | None:
    """Resolve a saved account's original proxy from ``identity_context.proxy_affinity``."""
    stored = account.get("identity_context") if isinstance(account, Mapping) else None
    affinity = stored.get("proxy_affinity") if isinstance(stored, Mapping) else None
    if isinstance(affinity, Mapping) and affinity:
        base = _configured_affinity_base(affinity, config)
        restored = _restore_session(base, affinity) if base else ""
        if restored:
            return restored
    normalized = normalize_proxy_url(fallback_proxy or "")
    return normalized or None


def _normalize_mailbox_proxy_raw(value: Any) -> str:
    proxy = str(value or "").strip()
    if not proxy:
        return ""
    if "://" not in proxy:
        proxy = "http://" + proxy
    return proxy


def legacy_mailbox_proxy_candidates(
    config: Mapping[str, Any] | None,
    *,
    operation_proxy: str | None = None,
) -> list[str]:
    """Resolve legacy mailbox proxy candidates from a config mapping."""
    if (
        _NATIVE_LEGACY_MAILBOX_PROXY_CANDIDATES is not None
        and (config is None or isinstance(config, dict))
        and (operation_proxy is None or isinstance(operation_proxy, str))
    ):
        try:
            return list(_NATIVE_LEGACY_MAILBOX_PROXY_CANDIDATES(config, operation_proxy))
        except TypeError:
            pass
    cfg = config if isinstance(config, Mapping) else {}
    email_cfg = _section(cfg, "email_registration")
    proxy_cfg = _section(cfg, "proxy")
    remail_cfg = _section(email_cfg, "remail")
    configured_pool = (
        cfg.get("mailbox_proxy_pool") or email_cfg.get("mailbox_proxy_pool") or remail_cfg.get("proxy_pool")
    )
    raw_values = (
        configured_pool
        if isinstance(configured_pool, (list, tuple))
        else re.split(r"[\r\n,;]+", str(configured_pool or ""))
    )
    items = raw_values if isinstance(raw_values, (list, tuple)) else [raw_values]
    values: list[str] = []
    for item in items:
        normalized = _normalize_mailbox_proxy_raw(item)
        if normalized and normalized not in values:
            values.append(normalized)
    primary = _normalize_mailbox_proxy_raw(
        cfg.get("mailbox_proxy")
        or email_cfg.get("mailbox_proxy")
        or proxy_cfg.get("mailbox_proxy")
        or proxy_cfg.get("mailbox")
    )
    if primary and primary not in values:
        values.insert(0, primary)
    fallback_enabled = email_cfg.get("mailbox_proxy_fallback_to_operation_proxy", True)
    if isinstance(fallback_enabled, str):
        fallback_enabled = fallback_enabled.strip().lower() not in {"0", "false", "no", "off"}
    if fallback_enabled:
        operation = _normalize_mailbox_proxy_raw(operation_proxy)
        if operation and operation not in values:
            values.append(operation)
    return values


def _parse_payment_proxy_pool(value: Any) -> list[str]:
    if value in (None, "", False):
        return []
    if isinstance(value, str):
        values: Any = re.split(r"[\r\n,;]+", value)
    elif isinstance(value, Mapping):
        values = value.get("proxies") or value.get("pool") or value.get("values") or []
    elif isinstance(value, (list, tuple, set)):
        values = value
    else:
        values = [value]
    return list(dict.fromkeys(entry.url for entry in parse_proxy_list(values)))


def payment_stage_proxy_pools(config: Mapping[str, Any], payment_method: Any) -> dict[str, list[str]]:
    """Resolve checkout/approve proxy pools for ``payment_method`` from config."""
    method_cfg = method_payment_config(config, payment_method)
    protocol = _section(config, "protocol_payments")
    named = _section(protocol, "proxy_pools")
    routes = _section(method_cfg, "stage_routes")

    def pool_for(stage: str, legacy_key: str) -> list[str]:
        configured = routes.get(stage)
        if isinstance(configured, Mapping):
            direct = _parse_payment_proxy_pool(configured.get("proxies"))
            pool_name = str(configured.get("pool") or "").strip()
        else:
            direct = []
            pool_name = str(configured or "").strip()
        if direct:
            return direct
        named_pool = _parse_payment_proxy_pool(named.get(pool_name))
        if named_pool:
            return named_pool
        for key in PAYMENT_LEGACY_POOL_KEYS[legacy_key]:
            legacy_pool = _parse_payment_proxy_pool(method_cfg.get(key))
            if legacy_pool:
                return legacy_pool
        return []

    return {
        "checkout": pool_for(PaymentStage.CHECKOUT.value, "checkout"),
        "approve": pool_for(PaymentStage.APPROVE.value, "approve"),
    }


__all__ = [
    "OperationProxyCandidate",
    "canonical_lane_pool",
    "canonical_payment_pools",
    "legacy_mailbox_proxy_candidates",
    "operation_proxy_candidates",
    "parse_lane_proxy_pool",
    "payment_stage_proxy_pools",
    "proxy_affinity",
    "proxy_pool_for",
    "resolve_affinity_proxy",
    "select_operation_proxy",
    "select_operation_proxy_candidate",
]
