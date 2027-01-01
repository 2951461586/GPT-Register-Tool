"""CLI boundary for protocol-payment commands.

The payment domain modules own checkout, provider, and persistence behavior.
This module only translates ``argparse`` values into those domain calls and
formats command results.  ``PaymentCommandContext`` keeps the legacy CLI's
replaceable hooks explicit so callers and tests do not depend on module globals.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..observability.operator_output import emit
from ..payment.routing import (
    PaymentRoutePlanner,
    method_payment_config as canonical_method_payment_config,
    parse_proxy_pool as canonical_parse_proxy_pool,
    payment_proxy_pools as canonical_payment_proxy_pools,
)

_LOGGER = logging.getLogger(__name__)


def _emit(text: str) -> None:
    emit(_LOGGER, "%s", text)


@dataclass(frozen=True)
class PaymentCommandContext:
    """Legacy CLI hooks required by payment command orchestration."""

    read_email_file: Callable[[str], list[str]]
    payment_method: Callable[[Any], str]
    resolve_access_token: Callable[[Any], tuple[str, Any]]
    payment_stage_args: Callable[..., tuple[Any, Any, Any, Any]]
    promotion_proxy_arg: Callable[..., Any]
    stage_country_overrides: Callable[..., dict[str, str]]
    payment_country: Callable[..., str]
    protocol_proxy_pool: Callable[[], list[str]]
    has_explicit_payment_proxy: Callable[[Any], bool]
    payment_proxy_pools: Callable[[str], Mapping[str, Any]] | None = None
    runtime_config: Mapping[str, Any] | None = None


def _safe_int(value: Any, default: int = 0) -> int:
    """Tolerant int cast for argparse/config values (never raises)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def protocol_proxy_pool(config: Mapping[str, Any]) -> list[str]:
    _raw_protocol: object = config.get("protocol_payments")
    protocol: dict = _raw_protocol if isinstance(_raw_protocol, dict) else {}
    configured = protocol.get("proxy_pool") or []
    return parse_proxy_pool(configured)


def parse_proxy_pool(value: Any) -> list[str]:
    """Normalize a proxy-pool option from comma/newline text or a sequence."""
    return canonical_parse_proxy_pool(value)


def payment_proxy_pools(config: Mapping[str, Any], payment_method: str) -> dict[str, list[str]]:
    """Return method-owned checkout/approve proxy pools.

    The canonical location is ``protocol_payments.methods.<method>``.  A
    legacy top-level method section is merged first so existing single-value
    configurations continue to work without inheriting another method's pool.
    """
    return canonical_payment_proxy_pools(config, payment_method)


def has_explicit_payment_proxy(args: Any) -> bool:
    return bool(
        getattr(args, "proxy_explicit", False)
        or any(
            parse_proxy_pool(getattr(args, name, None))
            for name in (
                "checkout_proxy",
                "checkout_proxy_pool",
                "provider_proxy",
                "approve_proxy",
                "approve_proxy_pool",
                "promotion_proxy",
            )
        )
    )


def _link_manager() -> Any:
    import sms_tool.payment.link_manager as link_manager

    return link_manager


def _emit_desktop_ipc(payload: Any, args: Any) -> None:
    if bool(getattr(args, "desktop_ipc", False)):
        from ..desktop.ipc import emit_result

        emit_result(payload, enabled=True)


def payment_country(payment_method: str, explicit: str = "") -> str:
    value = str(explicit or "").strip().upper()
    if value:
        return value

    payment_methods = _link_manager().PAYMENT_METHODS

    method = str(payment_method or "paypal").strip().lower().replace("-", "_")
    try:
        from ..config import CFG

        _raw_protocol: object = CFG.get("protocol_payments")
        protocol: Mapping = _raw_protocol if isinstance(_raw_protocol, Mapping) else {}
        _raw_methods: object = protocol.get("methods")
        methods: Mapping = _raw_methods if isinstance(_raw_methods, Mapping) else {}
        _raw_configured: object = methods.get(method)
        configured: Mapping = _raw_configured if isinstance(_raw_configured, Mapping) else {}
        _raw_countries: object = configured.get("stage_proxy_countries")
        countries: Mapping = _raw_countries if isinstance(_raw_countries, Mapping) else {}
        canonical = str(countries.get("checkout") or configured.get("checkout_country") or "").strip().upper()
        if canonical:
            return canonical
    except (ImportError, AttributeError, TypeError, ValueError, KeyError):
        # Config lookup is advisory: a missing/reshaped ``protocol_payments``
        # block falls back to the catalog's country below. The exception types are
        # narrowed so a real bug (e.g. a NameError) is no longer hidden.
        pass
    spec = payment_methods.get(method)
    return spec.country if spec else "US"


def _method_payment_config(
    config: Mapping[str, Any],
    payment_method: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return the method-owned payment config and merged stage proxies.

    ``protocol_payments.methods`` is the canonical owner.  A method's legacy
    top-level section remains a compatibility source for that same method, but
    a non-PayPal method must never inherit PayPal's stage routes.
    """
    method_cfg = canonical_method_payment_config(config, payment_method)
    stages = method_cfg.get("stage_proxies")
    return method_cfg, dict(stages) if isinstance(stages, Mapping) else {}


def _explicit_proxy_arg(args: Any) -> str | None:
    raw = str(getattr(args, "proxy", None) or "").strip()
    if not raw or not getattr(args, "proxy_explicit", False):
        return None

    from ..proxy.entry import resolve_proxy_value

    resolved = resolve_proxy_value(raw)
    if not resolved:
        raise ValueError("invalid --proxy value")
    return resolved


def payment_stage_args(
    args: Any,
    payment_method: str,
    config: Mapping[str, Any],
    *,
    apply_country_overrides: Callable[..., tuple[Any, Any, Any, Any]] | None = None,
) -> tuple[Any, Any, Any, Any]:
    explicit_proxy = _explicit_proxy_arg(args)
    explicit_checkout = (getattr(args, "checkout_proxy", None) or "").strip() or None
    explicit_provider = (getattr(args, "provider_proxy", None) or "").strip() or None
    explicit_approve = (getattr(args, "approve_proxy", None) or "").strip() or None
    method_cfg, method_stage = _method_payment_config(config, payment_method)
    configured_proxy = str(method_cfg.get("proxy") or "").strip() or None

    # An explicit shared proxy deliberately replaces configured stage routes.
    # Explicit per-stage options still win independently when no shared proxy
    # was supplied.
    proxy = explicit_proxy or configured_proxy
    if explicit_proxy:
        checkout_proxy = explicit_checkout
        provider_proxy = explicit_provider
        approve_proxy = explicit_approve
    else:
        checkout_proxy = explicit_checkout or method_stage.get("checkout") or method_cfg.get("checkout_proxy") or None
        provider_proxy = (
            explicit_provider
            or method_stage.get("provider")
            or method_stage.get("stripe_init")
            or method_cfg.get("provider_proxy")
            or method_cfg.get("stripe_init_proxy")
            or None
        )
        approve_proxy = (
            explicit_approve
            or method_stage.get("approve")
            or method_stage.get("confirm")
            or method_cfg.get("approve_proxy")
            or method_cfg.get("confirm_proxy")
            or provider_proxy
            or None
        )
    apply_overrides = apply_country_overrides or apply_stage_country_overrides
    return apply_overrides(
        args,
        proxy,
        checkout_proxy,
        provider_proxy,
        approve_proxy,
    )


def apply_stage_country_overrides(
    args: Any,
    proxy: Any,
    checkout_proxy: Any,
    provider_proxy: Any,
    approve_proxy: Any,
) -> tuple[Any, Any, Any, Any]:
    from ..paypal.proxy import rotate_proxy_session

    def apply(value: Any, option: str) -> Any:
        country = (getattr(args, option, None) or "").strip().upper()
        return rotate_proxy_session(value, country) if value and country else value

    return (
        proxy,
        apply(checkout_proxy, "checkout_proxy_country"),
        provider_proxy,
        apply(approve_proxy, "approve_proxy_country"),
    )


def promotion_proxy_arg(
    args: Any,
    payment_method: str,
    config: Mapping[str, Any],
) -> Any:
    """Resolve the optional promotion-update stage proxy."""
    explicit = (getattr(args, "promotion_proxy", None) or "").strip()
    if explicit:
        from ..paypal.proxy import rotate_proxy_session

        country = (getattr(args, "promotion_proxy_country", None) or "").strip().upper()
        return rotate_proxy_session(explicit, country) if country else explicit

    method_cfg, method_stage = _method_payment_config(config, payment_method)
    resolved = (
        method_stage.get("promotion")
        or method_stage.get("promotion_update")
        or method_stage.get("update")
        or method_cfg.get("promotion_proxy")
        or method_cfg.get("update_proxy")
    )
    value = (str(resolved).strip() or None) if resolved else None
    if value:
        from ..paypal.proxy import rotate_proxy_session

        country = (getattr(args, "promotion_proxy_country", None) or "").strip().upper()
        if country:
            value = rotate_proxy_session(value, country)
    return value


def stage_country_overrides(
    args: Any,
    payment_method: str = "paypal",
    config: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    method = str(payment_method or "paypal").strip().lower().replace("-", "_")
    raw_stage_countries: object = {}
    if config is not None:
        method_cfg, _ = _method_payment_config(config, method)
        raw_stage_countries = method_cfg.get("stage_proxy_countries")
    configured: Mapping[str, Any] = raw_stage_countries if isinstance(raw_stage_countries, Mapping) else {}

    countries = {
        str(key or "").strip().lower(): str(value or "").strip().upper()
        for key, value in configured.items()
        if str(value or "").strip()
    }
    if "promotion" not in countries:
        countries["promotion"] = (
            countries.get("promotion_update") or countries.get("update") or ("TH" if method == "gopay" else "")
        )
    for alias in ("promotion_update", "update"):
        countries.pop(alias, None)

    cli_values = {
        "checkout": (getattr(args, "checkout_proxy_country", None) or "").strip().upper(),
        "approve": (getattr(args, "approve_proxy_country", None) or "").strip().upper(),
        "promotion": (getattr(args, "promotion_proxy_country", None) or "").strip().upper(),
    }
    countries.update({key: value for key, value in cli_values.items() if value})
    return {key: value for key, value in countries.items() if value}


def resolve_payment_route(
    args: Any,
    payment_method: str,
    context: PaymentCommandContext,
) -> dict[str, Any]:
    """Compile one immutable route plan before authentication starts."""
    proxy, checkout_proxy, provider_proxy, approve_proxy = context.payment_stage_args(args, payment_method)
    # The desktop proxy-pool workflow deliberately does not accept a manual
    # exit-country override.  The planner derives the required country from
    # the payment method and probes the pool before any side effect.
    countries = (
        {} if getattr(args, "auto_proxy_country", False) else context.stage_country_overrides(args, payment_method)
    )
    target_country = context.payment_country(payment_method, getattr(args, "target_country", ""))
    checkout_country = str(getattr(args, "checkout_country", "") or target_country).strip().upper()
    promotion_proxy = context.promotion_proxy_arg(args, payment_method)
    _raw_configured_pools: object = (
        context.payment_proxy_pools(payment_method) if callable(context.payment_proxy_pools) else {}
    )
    configured_pools = _raw_configured_pools if isinstance(_raw_configured_pools, Mapping) else {}
    explicit_checkout_route = any(
        str(getattr(args, name, None) or "").strip()
        for name in ("checkout_proxy", "provider_proxy", "stripe_init_proxy", "payment_method_proxy", "confirm_proxy")
    )
    explicit_approve_route = any(
        str(getattr(args, name, None) or "").strip() for name in ("approve_proxy", "promotion_proxy")
    )
    stage_pools = {
        "checkout": parse_proxy_pool(getattr(args, "checkout_proxy_pool", None))
        or ([] if explicit_checkout_route else parse_proxy_pool(configured_pools.get("checkout"))),
        "approve": parse_proxy_pool(getattr(args, "approve_proxy_pool", None))
        or ([] if explicit_approve_route else parse_proxy_pool(configured_pools.get("approve"))),
    }

    source = dict(context.runtime_config or {})
    _raw_protocol: object = source.get("protocol_payments")
    protocol: Mapping = _raw_protocol if isinstance(_raw_protocol, Mapping) else {}
    source["protocol_payments"] = {**dict(protocol), "proxy_pool": context.protocol_proxy_pool()}
    options: dict[str, Any] = {
        "target_country": target_country,
        "checkout_country": checkout_country,
        "approve_country": countries.get("approve") or "",
        "stage_proxy_countries": countries,
        "checkout_proxy_pool": stage_pools["checkout"],
        "approve_proxy_pool": stage_pools["approve"],
        "use_protocol_proxy_pool": True,
        "auto_proxy_country": bool(getattr(args, "auto_proxy_country", False)),
    }
    explicit_stages: dict[str, Any] = {}
    if not stage_pools["checkout"] and checkout_proxy:
        options["checkout_proxy"] = checkout_proxy
        explicit_stages.update({"auth_gate": checkout_proxy, "checkout": checkout_proxy})
    if not stage_pools["checkout"] and provider_proxy:
        options["provider_proxy"] = provider_proxy
        explicit_stages.update(
            {
                "stripe_init": provider_proxy,
                "payment_method": provider_proxy,
                "confirm": provider_proxy,
                "redirect": provider_proxy,
                "poll": provider_proxy,
            }
        )
    if not stage_pools["approve"] and approve_proxy:
        options["approve_proxy"] = approve_proxy
        explicit_stages["approve"] = approve_proxy
    if not stage_pools["approve"] and promotion_proxy:
        options["promotion_proxy"] = promotion_proxy
        explicit_stages["promotion"] = promotion_proxy
    elif not stage_pools["approve"] and approve_proxy:
        explicit_stages["promotion"] = approve_proxy
    if explicit_stages:
        options["stage_proxies"] = explicit_stages
    if bool(getattr(args, "proxy_explicit", False)) and proxy:
        options["proxy"] = proxy
        options["checkout_proxy_pool"] = []
        options["approve_proxy_pool"] = []

    try:
        plan = PaymentRoutePlanner(source).plan(
            payment_method,
            options=options,
            default_proxy=proxy,
        )
    except RuntimeError as exc:
        message = str(exc)
        stage = "approve" if "approve" in message else "checkout" if "checkout" in message else "payment"
        return {
            "ok": False,
            "error": "payment_proxy_pool_unavailable",
            "error_stage": f"{stage}_proxy_pool",
            "pool_stage": stage,
            "target_country": target_country,
            "attempts": [],
            "stage_pool_attempts": {},
        }

    adapter = plan.to_adapter_options()
    if provider_proxy and not stage_pools["checkout"]:
        adapter["provider_proxy"] = provider_proxy
    if promotion_proxy and not stage_pools["approve"]:
        promotion_country = str(countries.get("promotion") or "").strip().upper()
        if promotion_country:
            from ..paypal.proxy import rotate_proxy_session

            promotion_proxy = rotate_proxy_session(promotion_proxy, promotion_country)
        adapter["promotion_proxy"] = promotion_proxy
    stage_pool_attempts = {
        stage: [dict(item) for item in attempts] for stage, attempts in plan.attempts.items() if attempts
    }
    attempts = [item for values in stage_pool_attempts.values() for item in values]
    return {
        "ok": True,
        "proxy": plan.proxy_for("auth_gate") or plan.checkout_proxy,
        "checkout_proxy": adapter.get("checkout_proxy"),
        "provider_proxy": adapter.get("provider_proxy"),
        "approve_proxy": adapter.get("approve_proxy"),
        "promotion_proxy": adapter.get("promotion_proxy"),
        "stage_countries": countries,
        "checkout_proxy_pool": stage_pools["checkout"],
        "approve_proxy_pool": stage_pools["approve"],
        "target_country": target_country,
        "checkout_country": checkout_country,
        "used_pool": any(stage_pools.values()) or bool(context.protocol_proxy_pool()),
        "attempts": attempts,
        "stage_pool_attempts": stage_pool_attempts,
        "payment_route_plan": plan,
        "route_plan": plan.public_dict(),
    }


def resolve_access_token(args: Any, *, stderr: Any = None) -> tuple[str, Any]:
    at = (getattr(args, "at", None) or "").strip()
    if at:
        return at, None

    email = (getattr(args, "email", None) or "").strip()
    session_file = (getattr(args, "session_file", None) or "").strip()
    if not email and not session_file:
        return "", None

    from ..session.refresh import load_seed_session

    with contextlib.redirect_stdout(stderr or sys.stderr):
        data, _ = load_seed_session(email=email, session_file=session_file)
    if not isinstance(data, dict):
        return "", None

    def nested(mapping: Any, *keys: str) -> str:
        value = mapping
        for key in keys:
            if not isinstance(value, dict):
                return ""
            value = value.get(key)
        return str(value or "").strip()

    access_token = next(
        (
            value
            for value in (
                str(data.get("access_token") or "").strip(),
                str(data.get("accessToken") or "").strip(),
                nested(data, "auth_session", "access_token"),
                nested(data, "auth_session", "accessToken"),
                nested(data, "session", "access_token"),
                nested(data, "session", "accessToken"),
            )
            if value
        ),
        "",
    )
    return access_token, data


def _method_dependency_map() -> dict[str, tuple[str, ...]]:
    """Importable packages each payment method's adapter requires (offline probe)."""
    curl = ("curl_cffi",)
    return {
        "paypal": curl,
        "upi": ("curl_cffi", "qrcode", "PIL"),
        "ideal": curl,
        "pix": curl,
        "kakao": curl,
        "blik": curl,
        "twint": curl,
        "direct_card": curl,
        "momo": curl,
        "gopay": curl,
        "gcash": curl,
        "grabpay": curl,
    }


def _probe_dependencies(packages: tuple[str, ...]) -> dict[str, bool]:
    from importlib.util import find_spec

    available = {}
    for package in packages:
        try:
            available[package] = find_spec(package) is not None
        except (ImportError, ValueError):
            available[package] = False
    return available


def list_payment_methods() -> None:
    methods = _link_manager().supported_payment_methods()
    dependency_map = _method_dependency_map()
    for method in methods:
        if isinstance(method, dict):
            key = str(method.get("key") or "").strip().lower()
            if key in dependency_map:
                method["dependencies"] = _probe_dependencies(dependency_map[key])
    _emit(json.dumps({"ok": True, "methods": methods}, ensure_ascii=False, indent=2))


def extract_server_quota(args: Any, context: PaymentCommandContext) -> None:
    """Print the external paylink server's remaining CDK quota as JSON."""
    result = _link_manager().query_extract_server_cdk(runtime_config=context.runtime_config)
    if bool(getattr(args, "desktop_ipc", False)):
        _emit_desktop_ipc(result, args)
    else:
        _emit(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(1)


def payment_operation(args: Any, context: PaymentCommandContext) -> None:
    """List or resolve payment idempotency ledger records (runtime/payment_operations)."""
    from ..operation_journal import PaymentOperationStore

    action = [str(part).strip() for part in (getattr(args, "payment_operation", None) or [])]
    store = PaymentOperationStore.from_config(context.runtime_config or {})
    if action and action[0] == "list":
        records = store.list_records()
        blocked = [row for row in records if row["replay_blocked"]]
        result: dict[str, Any] = {
            "ok": True,
            "records": records,
            "total": len(records),
            "replay_blocked": len(blocked),
        }
    elif action and action[0] == "resolve" and len(action) >= 3:
        try:
            result = store.resolve(
                action[1],
                verdict=action[2],
                note=str(getattr(args, "payment_operation_note", None) or ""),
            )
        except ValueError as exc:
            result = {"ok": False, "error": str(exc)}
    else:
        result = {
            "ok": False,
            "error": "payment_operation_usage",
            "usage": "--payment-operation list | --payment-operation resolve <id> <paid|failed>",
        }
    if bool(getattr(args, "desktop_ipc", False)):
        _emit_desktop_ipc(result, args)
    else:
        _emit(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(1)


def seashore_quota(args: Any, context: PaymentCommandContext) -> None:
    """Sign in to the Seashore publisher API and print the CDK quota as JSON."""
    result = _link_manager().query_seashore_quota(runtime_config=context.runtime_config)
    if bool(getattr(args, "desktop_ipc", False)):
        _emit_desktop_ipc(result, args)
    else:
        _emit(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(1)


def test_payment_proxies(args: Any, context: PaymentCommandContext) -> None:
    from ..paypal.proxy import (
        probe_proxy,
        proxy_state_from_config,
        redact_proxy_url,
        rotate_proxy_session,
        select_proxy_from_pool,
    )
    from ..config import current_config_data

    proxy_state = proxy_state_from_config(current_config_data())
    # This is an interactive diagnostic, not a payment attempt. Keep each
    # network leg bounded so a dead proxy cannot leave the modal apparently
    # frozen for several minutes across scheme and provider fallbacks.
    probe_timeout = 3.0
    method = context.payment_method(args)
    proxy, checkout_proxy, _, approve_proxy = context.payment_stage_args(args, method)
    promotion_proxy = context.promotion_proxy_arg(args, method)
    countries = {} if getattr(args, "auto_proxy_country", False) else context.stage_country_overrides(args, method)
    default_country = context.payment_country(method, getattr(args, "target_country", ""))
    pool = context.protocol_proxy_pool()
    _raw_configured_pools: object = context.payment_proxy_pools(method) if callable(context.payment_proxy_pools) else {}
    configured_pools = _raw_configured_pools if isinstance(_raw_configured_pools, Mapping) else {}
    stage_pools = {
        "checkout": parse_proxy_pool(getattr(args, "checkout_proxy_pool", None))
        or parse_proxy_pool(configured_pools.get("checkout")),
        "approve": parse_proxy_pool(getattr(args, "approve_proxy_pool", None))
        or parse_proxy_pool(configured_pools.get("approve")),
    }
    use_pool = not context.has_explicit_payment_proxy(args) and not (proxy or checkout_proxy) and bool(pool)
    stage_values = {
        "checkout": checkout_proxy or proxy,
        "approve": approve_proxy or proxy,
        "update": promotion_proxy or proxy,
    }
    stage_country_keys = {"checkout": "checkout", "approve": "approve", "update": "promotion"}
    stages: dict[str, Any] = {}
    for stage, proxy in stage_values.items():
        expected = countries.get(stage_country_keys[stage], "") or default_country
        # GoPay's promotion stage is a provider contract rather than a user
        # setting; retain the canonical backend rule in automatic mode.
        if getattr(args, "auto_proxy_country", False) and method == "gopay":
            if stage == "approve":
                expected = "JP"
            elif stage == "update":
                expected = "TH"
        candidate = proxy or ""
        attempts = []
        result = None
        stage_pool = stage_pools.get("approve" if stage in {"approve", "update"} else "checkout") or (
            pool if use_pool else []
        )
        if stage_pool:
            candidate, attempts = select_proxy_from_pool(
                stage_pool, expected, stage, state=proxy_state, timeout=probe_timeout
            )
            if not candidate:
                stages[stage] = {
                    "ok": False,
                    "stage": stage,
                    "expected_country": expected,
                    "error": "payment_proxy_pool_unavailable",
                    "proxy": "DIRECT",
                    "attempts": attempts,
                }
                continue
            stages[stage] = {
                **attempts[-1],
                "proxy": redact_proxy_url(candidate),
                "attempts": attempts,
            }
            continue
        for attempt in range(1, 3):
            if attempt > 1 and candidate:
                candidate = rotate_proxy_session(candidate, expected)
            result = probe_proxy(
                candidate,
                expected_country=expected,
                stage=stage,
                state=proxy_state,
                timeout=probe_timeout,
            )
            attempts.append({"attempt": attempt, "ok": result.ok, "error": result.error})
            if result.ok:
                break
        if result is None:
            # ``range(1, 3)`` always runs, but keep the contract explicit so a
            # future refactor cannot index a missing probe result.
            raise RuntimeError(f"proxy probe did not run for stage {stage}")
        stages[stage] = {
            **result.to_dict(),
            "proxy": redact_proxy_url(candidate),
            "attempts": attempts,
        }
    ok = all(bool(item.get("ok")) for item in stages.values())
    payload = {"ok": ok, "payment_method": method, "stages": stages}
    desktop_ipc = bool(getattr(args, "desktop_ipc", False))
    _emit_desktop_ipc(payload, args)
    _emit(json.dumps(payload, ensure_ascii=False, indent=2))
    # A failed probe is a valid desktop result (rendered per stage); only the
    # plain CLI path signals it through a non-zero exit for scripting.
    if not ok and not desktop_ipc:
        raise SystemExit(3)


def check_payment_qualification(args: Any, context: PaymentCommandContext) -> None:
    """批次检测支付资格（只读 checkout 能力探测），并把结果写回账号。

    Lives in the payment command boundary, not in ``commands/accounts.py``:
    the probe is payment-lane code and ``scripts/lane_coupling_ratchet.py``
    freezes which modules may import it. Success means "the probe answered"
    (including a conclusive 无可用); ``eligible`` is counted separately.
    """
    from ..payment.qualification_batch import refresh_payment_qualification
    from ..storage import list_paypal_accounts

    emails = context.read_email_file(getattr(args, "email_file", ""))
    if getattr(args, "email", None):
        emails = [(args.email or "").strip()]
    emails = [email for email in dict.fromkeys(str(item or "").strip().lower() for item in emails) if email]
    if not emails:
        emails = [str(row.get("email") or "").strip() for row in list_paypal_accounts()]
    result = refresh_payment_qualification(
        emails=emails,
        workers=max(1, _safe_int(getattr(args, "quota_workers", 4) or getattr(args, "workers", 4) or 4, 4)),
        proxy=getattr(args, "proxy", None),
        proxy_pool=getattr(args, "proxy_pool", None),
        timeout=max(5, _safe_int(getattr(args, "refresh_timeout", 45) or 45, 45)),
        method=getattr(args, "payment_qualification_method", "") or "",
        country=getattr(args, "payment_qualification_country", "") or "",
        probe_all_methods=bool(getattr(args, "payment_qualification_all_methods", False)) or None,
    )
    _print_payment_qualification_summary(result)
    desktop_ipc = bool(getattr(args, "desktop_ipc", False))
    if desktop_ipc:
        _emit_desktop_ipc(result, args)
    else:
        _emit(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(3)


def _print_payment_qualification_summary(result: Mapping[str, Any]) -> None:
    """Staged operator lines: one summary + per-state failures.

    A failed account shows the badge *and* the raw reason, because 检测失败 alone
    cannot tell an operator whether to rotate the exit or refresh the token.
    """
    _raw_results: object = result.get("results")
    rows = [item for item in (_raw_results if isinstance(_raw_results, list) else []) if isinstance(item, dict)]
    answered = sum(1 for item in rows if item.get("ok"))
    if result.get("abort_reason"):
        _emit(f"[!] 批次已中止：{result.get('abort_reason')}")
    _raw_warnings: object = result.get("warnings")
    for warning in _raw_warnings if isinstance(_raw_warnings, list) else []:
        if not isinstance(warning, dict):
            continue
        # Non-fatal environment findings (a Stripe-denied egress pool) still
        # belong in the operator's terminal, not only in the JSON payload.
        detail = str(warning.get("detail") or warning.get("code") or "").strip()
        if detail:
            _emit(f"[!] {detail}")
    _emit(
        f"[*] 支付资格检测完成：共 {len(rows)} 个账号，已判定 {answered}，"
        f"可用 {_safe_int(result.get('eligible'))}，无可用 {_safe_int(result.get('ineligible'))}，"
        f"AT失效 {_safe_int(result.get('auth_invalid'))}，"
        f"出口被拒 {_safe_int(result.get('egress_denied'))}，"
        f"检测失败 {_safe_int(result.get('probe_failed'))}"
    )
    for item in rows:
        if item.get("ok"):
            continue
        _raw_probe: object = item.get("probe")
        probe = _raw_probe if isinstance(_raw_probe, dict) else {}
        badge = str(item.get("payment_qualification") or "检测失败")
        reason = str(probe.get("error") or probe.get("error_code") or item.get("error") or "")
        detail = f" ({reason[:120]})" if reason else ""
        _emit(f"[!] {item.get('email') or ''}: {badge}{detail}")


def _apply_team_trial_options(args: Any, method: str, target: dict[str, Any]) -> None:
    if method != "team_trial":
        return
    target["workspace_name"] = str(getattr(args, "team_workspace_name", None) or "MyTeam").strip()
    target["seat_quantity"] = _safe_int(getattr(args, "team_seat_quantity", 5), 5)
    target["verify_eligibility"] = not bool(getattr(args, "skip_team_eligibility_check", False))


def _payment_route_kwargs(args: Any, route: Mapping[str, Any], *, include_plan: bool = False) -> dict[str, Any]:
    """Build the per-stage proxy kwargs shared by the batch and single-link paths."""
    kwargs: dict[str, Any] = {
        "checkout_proxy": route["checkout_proxy"],
        "checkout_proxy_pool": route.get("checkout_proxy_pool") or [],
        "provider_proxy": route["provider_proxy"],
        "stripe_init_proxy": getattr(args, "stripe_init_proxy", None),
        "payment_method_proxy": getattr(args, "payment_method_proxy", None),
        "confirm_proxy": getattr(args, "confirm_proxy", None),
        "approve_proxy": route["approve_proxy"],
        "approve_proxy_pool": route.get("approve_proxy_pool") or [],
        "redirect_proxy": getattr(args, "redirect_proxy", None),
        "promotion_proxy": route["promotion_proxy"],
        "stage_proxy_countries": route["stage_countries"],
        "auto_proxy_country": bool(getattr(args, "auto_proxy_country", False)),
        "require_zero": not getattr(args, "no_require_zero", False),
    }
    if include_plan:
        kwargs["payment_route_plan"] = route.get("payment_route_plan")
    return kwargs


def _queue_paypal_authorization(args: Any, result: dict[str, Any]) -> None:
    """Enqueue the BA authorization for a freshly generated PayPal link."""
    try:
        from ..paypal.authorization_queue import enqueue_paypal_ba_authorization

        queued = enqueue_paypal_ba_authorization(
            email=str(getattr(args, "email", None) or ""),
            approval_url=str(result.get("url") or ""),
            batch_id=str(getattr(args, "payment_batch_id", None) or ""),
        )
        result["authorization_queued"] = True
        result["authorization_queue_id"] = queued.get("id", "")
        result["authorization_status"] = queued.get("status", "pending")
    except ValueError as exc:
        # The link itself is valid; report *why* no authorization was queued
        # instead of silently omitting the fields the batch view reads.
        result["authorization_queued"] = False
        result["authorization_error"] = str(exc)


def _extract_payment_link_batch(
    args: Any,
    context: PaymentCommandContext,
    method: str,
    output: Any,
    payment_progress: Any,
    selected_route: Any,
) -> None:
    """Run the email-file batch branch of ``extract_payment_link``."""
    email_file = str(getattr(args, "email_file", None) or "").strip()
    if method == "blik" and not getattr(args, "payment_probe_only", False):
        err = "BLIK is single-account only; use --email or --session-file with --blik-code"
        output({"ok": False, "error": err})
        raise SystemExit(2)

    from ..payment.batch import run_payment_batch

    emails = context.read_email_file(email_file)
    if getattr(args, "email", None):
        emails.insert(0, str(args.email).strip())
    if not emails:
        output({"ok": False, "error": "email file contains no accounts"})
        raise SystemExit(1)
    token_map: dict[str, Any] = {}
    token_map_file = str(getattr(args, "payment_token_map", None) or "").strip()
    if token_map_file:
        try:
            loaded = json.loads(Path(token_map_file).read_text(encoding="utf-8-sig"))
            _raw_token_map: object = loaded
            token_map = _raw_token_map if isinstance(_raw_token_map, dict) else {}
        except (OSError, ValueError, TypeError):
            token_map = {}
    route = selected_route()
    payment_kwargs = _payment_route_kwargs(args, route)
    payment_kwargs["target_country"] = route["target_country"]
    payment_kwargs["checkout_country"] = route["checkout_country"]
    _apply_team_trial_options(args, method, payment_kwargs)
    try:
        report = run_payment_batch(
            emails,
            payment_method=method,
            workers=getattr(args, "workers", 1),
            batch_id=getattr(args, "payment_batch_id", "") or "",
            proxy=route["proxy"],
            payment_kwargs=payment_kwargs,
            jit_refresh=not getattr(args, "no_jit_at_refresh", False),
            probe_only=bool(getattr(args, "payment_probe_only", False)),
            matrix=getattr(args, "payment_matrix", None),
            canary=getattr(args, "payment_canary", 0),
            retries=getattr(args, "payment_retries", 3),
            timeout=getattr(args, "refresh_timeout", 30),
            progress=payment_progress,
            access_tokens=token_map,
            resume_checkpoint=bool(getattr(args, "payment_resume_checkpoint", False)),
        )
    except RuntimeError as exc:
        output({"ok": False, "error": str(exc)})
        raise SystemExit(3)
    output(report)
    counts = report.get("counts", {})
    if (getattr(args, "payment_probe_only", False) and not report.get("ok")) or (
        not getattr(args, "payment_probe_only", False) and not counts.get("completed")
    ):
        raise SystemExit(3)


def extract_payment_link(args: Any, context: PaymentCommandContext) -> None:
    """Extract a supported protocol payment link from an AT or saved account."""
    from ..desktop.ipc import emit_event, emit_result

    def output(payload: Any) -> None:
        emit_result(payload, enabled=bool(getattr(args, "desktop_ipc", False)))

    method = context.payment_method(args)
    # AT recovery strategy for the JIT gate. Carried via env so the in-process
    # batch's ``ensure_payment_access_token`` call needs no extra parameter
    # threaded through the batch layer. ``web_session`` skips the mailbox-OTP
    # strategy, which is what made a 401 account hang the batch for minutes.
    relogin_mode = str(getattr(args, "payment_relogin_mode", "") or "").strip()
    if relogin_mode:
        os.environ["PAYMENT_RELOGIN_MODE"] = relogin_mode
    else:
        os.environ.pop("PAYMENT_RELOGIN_MODE", None)

    def payment_progress(event: Mapping[str, Any]) -> None:
        emit_event({"domain": "payment", **dict(event or {})})

    def selected_route() -> dict[str, Any]:
        try:
            route = resolve_payment_route(args, method, context)
        except ValueError as exc:
            output({"ok": False, "error": str(exc)})
            raise SystemExit(2) from exc
        if not route.get("ok"):
            output(route)
            raise SystemExit(3)
        return route

    if str(getattr(args, "email_file", None) or "").strip():
        _extract_payment_link_batch(args, context, method, output, payment_progress, selected_route)
        return

    route: dict[str, Any] | None = None
    at = ""
    auth_context = None
    if not str(getattr(args, "at", None) or "").strip() and (
        getattr(args, "email", None) or getattr(args, "session_file", None)
    ):
        from ..payment.auth import ensure_payment_access_token, public_payment_auth_result

        legacy_at, legacy_context = context.resolve_access_token(args)
        route = selected_route()
        auth = ensure_payment_access_token(
            email=str(getattr(args, "email", None) or ""),
            session_file=str(getattr(args, "session_file", None) or ""),
            proxy=route["proxy"],
            # pi-lens-ignore: unchecked-throwing-call-python
            timeout=min(max(10, int(getattr(args, "refresh_timeout", 30) or 30)), 300),
            relogin_on_401=not getattr(args, "no_jit_at_refresh", False),
        )
        if not auth.get("ok"):
            if auth.get("error") == "missing_access_token" and legacy_at:
                at, auth_context = legacy_at, legacy_context
            else:
                _emit(json.dumps(public_payment_auth_result(auth), ensure_ascii=False, indent=2))
                raise SystemExit(3)
        else:
            at = str(auth.get("access_token") or "")
            auth_context = auth.get("auth_context")
    else:
        at, auth_context = context.resolve_access_token(args)
    if not at:
        _emit(
            json.dumps(
                {
                    "ok": False,
                    "error": "selected account has no Access Token"
                    if (getattr(args, "email", None) or getattr(args, "session_file", None))
                    else "missing --at (Access Token)",
                },
                ensure_ascii=False,
            )
        )
        raise SystemExit(1)
    if route is None:
        route = selected_route()

    kwargs = _payment_route_kwargs(args, route, include_plan=True)
    kwargs["probe_only"] = bool(getattr(args, "payment_probe_only", False))
    if route["target_country"]:
        kwargs["target_country"] = route["target_country"]
    if route["checkout_country"]:
        kwargs["checkout_country"] = route["checkout_country"]
    if method == "paypal":
        kwargs["require_ba_token"] = bool(getattr(args, "require_ba_token", False))
    if method == "upi":
        kwargs["payment_country"] = (getattr(args, "payment_country", None) or "IN").strip().upper()
        kwargs["qr_path"] = getattr(args, "qr_path", None)
    if method == "blik":
        kwargs["blik_code"] = getattr(args, "blik_code", None)
    _apply_team_trial_options(args, method, kwargs)

    result = _link_manager().generate_payment_link(
        access_token=at,
        proxy=route["proxy"],
        payment_method=method,
        auth_context=auth_context,
        paypal_generation_type=getattr(args, "paypal_generation_type", None),
        progress=payment_progress,
        **kwargs,
    )
    if method == "paypal" and result.get("ok") and result.get("url"):
        _queue_paypal_authorization(args, result)
    _emit(json.dumps(result, ensure_ascii=False, indent=2))
    if not result.get("ok"):
        raise SystemExit(3)


def protocol_card_payment(args: Any, context: PaymentCommandContext) -> None:
    """Execute non-CAPTCHA Stripe Hosted (cs_) or Custom (oaics_) quote/payment."""
    lm = _link_manager()
    quote_only = bool(getattr(args, "protocol_card_quote", False))
    read_only = bool(getattr(args, "protocol_read_only", False)) or quote_only
    checkout_url = str(getattr(args, "checkout_url", None) or "").strip()
    publishable_key = str(getattr(args, "stripe_publishable_key", None) or "").strip()
    payment_method_id = str(getattr(args, "payment_method_id", None) or "").strip()
    card_file = str(getattr(args, "card_file", None) or "").strip()
    country = (
        str(getattr(args, "checkout_country", None) or getattr(args, "target_country", None) or "US").strip().upper()
    )
    proxy = str(
        getattr(args, "provider_proxy", None)
        or getattr(args, "checkout_proxy", None)
        or getattr(args, "proxy", None)
        or ""
    ).strip()
    timeout = max(5, _safe_int(getattr(args, "refresh_timeout", 30) or 30, 30))

    if not checkout_url:
        payload = {
            "ok": False,
            "error": "--checkout-url is required",
            "error_code": "missing_protocol_payment_args",
        }
        _emit_desktop_ipc(payload, args)
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        raise SystemExit(2)

    card: dict[str, str] | None = None
    if not read_only and not payment_method_id:
        from ..payment.card_source import resolve_card_source

        try:
            card = resolve_card_source(card_file).next_card()
        except lm.ProtocolPaymentError as exc:
            payload = {"ok": False, "error": str(exc), "error_code": exc.error_code}
            _emit_desktop_ipc(payload, args)
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            raise SystemExit(2) from exc

    access_token, auth_ctx = context.resolve_access_token(args)
    cookie_header = str(auth_ctx.get("cookie_header") or "") if isinstance(auth_ctx, Mapping) else ""
    account_id = str(auth_ctx.get("account_id") or "") if isinstance(auth_ctx, Mapping) else ""
    identity_ctx = auth_ctx.get("identity_context") if isinstance(auth_ctx, Mapping) else None
    fingerprint_profile = (
        str(
            auth_ctx.get("auth_fingerprint_profile")
            or (identity_ctx.get("fingerprint_key") if isinstance(identity_ctx, Mapping) else "")
            or ""
        ).strip()
        if isinstance(auth_ctx, Mapping)
        else ""
    )
    device_id = str(
        getattr(args, "device_id", None)
        or (auth_ctx.get("device_id") if isinstance(auth_ctx, Mapping) else "")
        or (identity_ctx.get("device_id") if isinstance(identity_ctx, Mapping) else "")
        or ""
    ).strip()
    runtime_cfg = (
        None if read_only else (context.runtime_config if context.runtime_config is not None else lm._config_data())
    )
    expected_minor: int | None = None
    plan_amount_minor: int | None = None
    checkout_plan = str(getattr(args, "checkout_plan", None) or "").strip()
    if checkout_plan:
        # Also resolved for quotes: the result shows the catalog price next to the
        # amount actually due (e.g. "20.00 USD / 0.00 USD" for a Plus trial). Only
        # a real payment passes it on as the guard.
        from ..payment.pricing_config import expected_amount_minor, fetch_pricing_config

        try:
            rows = fetch_pricing_config(country, proxy=proxy, timeout=timeout)
            plan_amount_minor = expected_amount_minor(rows, checkout_plan, country=country)
        except lm.ProtocolPaymentError:
            # Advisory: a missing price table must not block a checkout the
            # operator already has in hand.
            plan_amount_minor = None
        if not read_only:
            expected_minor = plan_amount_minor
    fp_kw = {"fingerprint_profile": fingerprint_profile} if fingerprint_profile else {}
    try:
        result = lm.execute_protocol_card_payment(
            checkout_url,
            publishable_key=publishable_key,
            card=card,
            payment_method_id=payment_method_id,
            access_token=access_token,
            cookie_header=cookie_header,
            account_id=account_id,
            device_id=device_id,
            country=country,
            proxy=proxy,
            timeout=timeout,
            read_only=read_only,
            quote_only=quote_only,
            runtime_config=runtime_cfg,
            auto_3ds=bool(getattr(args, "protocol_auto_3ds", False)),
            expected_amount_minor=expected_minor,
            **fp_kw,
        )
    except lm.ProtocolPaymentError as exc:
        result = {
            "ok": False,
            "status": "failed",
            "error": str(exc),
            "error_code": exc.error_code,
            "error_stage": exc.error_stage,
            "retryable": exc.retryable,
            "status_code": exc.status_code,
        }
    if plan_amount_minor is not None and isinstance(result, dict):
        # Catalog price of the selected plan, so the dialog can show
        # "catalog / due" instead of a bare due amount.
        result.setdefault("plan_amount_minor", plan_amount_minor)
    _emit_desktop_ipc(result, args)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    if not result.get("ok"):
        raise SystemExit(3)


# ─── Product lines beyond the subscription checkout ─────────────────────────


def _product_line_context(args: Any, context: PaymentCommandContext) -> tuple[str, dict[str, Any]]:
    """Access token + the credential-free route fields the three product lines share."""
    access_token, auth_ctx = context.resolve_access_token(args)
    ctx = auth_ctx if isinstance(auth_ctx, Mapping) else {}
    identity = ctx.get("identity_context")
    identity_map: Mapping[str, Any] = identity if isinstance(identity, Mapping) else {}
    return str(access_token or ""), {
        "account_id": str(ctx.get("account_id") or ""),
        "cookie_header": str(ctx.get("cookie_header") or ""),
        "device_id": str(
            getattr(args, "device_id", None) or ctx.get("device_id") or identity_map.get("device_id") or ""
        ),
        "fingerprint_profile": str(ctx.get("auth_fingerprint_profile") or identity_map.get("fingerprint_key") or ""),
        "proxy": str(getattr(args, "proxy", None) or ""),
        "timeout": max(5, _safe_int(getattr(args, "refresh_timeout", 30) or 30, 30)),
    }


def _emit_product_line(result: Mapping[str, Any], args: Any) -> None:
    _emit_desktop_ipc(result, args)
    sys.stdout.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    if not result.get("ok"):
        raise SystemExit(3)


def upgrade_plan(args: Any, context: PaymentCommandContext) -> None:
    """Preview (default) or submit a subscription plan upgrade (proration)."""
    from ..payment import upgrade as upgrade_proto
    from ..payment.protocol_pay_common import ProtocolPaymentError

    plan = str(getattr(args, "upgrade_plan", None) or "").strip()
    token, ctx = _product_line_context(args, context)
    if not plan or not token:
        _emit_product_line(
            {
                "ok": False,
                "error": "--upgrade-plan needs a plan and an access token (--at / --email / --session-file)",
                "error_code": "missing_upgrade_args",
            },
            args,
        )
        return
    try:
        result = upgrade_proto.submit_upgrade(
            plan=plan,
            access_token=token,
            confirm=bool(getattr(args, "upgrade_confirm", False)),
            account_id=ctx["account_id"],
            payment_method_id=str(getattr(args, "payment_method_id", None) or ""),
            cookie_header=ctx["cookie_header"],
            device_id=ctx["device_id"],
            proxy=ctx["proxy"],
            timeout=ctx["timeout"],
        )
    except ProtocolPaymentError as exc:
        result = {"ok": False, "state": "failed", "error": str(exc), "error_code": exc.error_code}
    _emit_product_line(result, args)


def buy_credits(args: Any, context: PaymentCommandContext) -> None:
    """Create a hosted checkout for Codex credits (quote only; pays nothing)."""
    from ..payment.checkout_variants import create_credit_checkout
    from ..payment.protocol_pay_common import ProtocolPaymentError

    token, ctx = _product_line_context(args, context)
    if not token:
        _emit_product_line(
            {"ok": False, "error": "--buy-credits needs an access token", "error_code": "missing_credits_args"},
            args,
        )
        return
    country = (
        str(getattr(args, "checkout_country", None) or getattr(args, "target_country", None) or "US").strip().upper()
    )
    try:
        result = create_credit_checkout(
            quantity=_safe_int(getattr(args, "buy_credits", 500) or 500, 500),
            access_token=token,
            country=country,
            account_id=ctx["account_id"],
            cookie_header=ctx["cookie_header"],
            device_id=ctx["device_id"],
            fingerprint_profile=ctx["fingerprint_profile"],
            proxy=ctx["proxy"],
            timeout=ctx["timeout"],
        )
    except ProtocolPaymentError as exc:
        result = {"ok": False, "state": "failed", "error": str(exc), "error_code": exc.error_code}
    _emit_product_line(result, args)


def redeem_plan(args: Any, context: PaymentCommandContext) -> None:
    """Create the promo-free paid checkout used by the redeem flow (quote only)."""
    from ..payment.checkout_variants import create_redeem_checkout
    from ..payment.protocol_pay_common import ProtocolPaymentError

    token, ctx = _product_line_context(args, context)
    plan = str(getattr(args, "redeem_plan", None) or "").strip()
    if not token or not plan:
        _emit_product_line(
            {
                "ok": False,
                "error": "--redeem-plan needs a plan and an access token",
                "error_code": "missing_redeem_args",
            },
            args,
        )
        return
    country = (
        str(getattr(args, "checkout_country", None) or getattr(args, "target_country", None) or "US").strip().upper()
    )
    try:
        result = create_redeem_checkout(
            plan=plan,
            access_token=token,
            country=country,
            account_id=ctx["account_id"],
            cookie_header=ctx["cookie_header"],
            device_id=ctx["device_id"],
            fingerprint_profile=ctx["fingerprint_profile"],
            proxy=ctx["proxy"],
            timeout=ctx["timeout"],
        )
    except ProtocolPaymentError as exc:
        result = {"ok": False, "state": "failed", "error": str(exc), "error_code": exc.error_code}
    _emit_product_line(result, args)


def create_plan_checkout_link(args: Any, context: PaymentCommandContext) -> None:
    """Create a subscription checkout link (cs_/oaics_) for a plan; pays nothing."""
    lm = _link_manager()

    plan = str(getattr(args, "create_plan_checkout", None) or "").strip()
    token, ctx = _product_line_context(args, context)
    if not token or not plan:
        _emit_product_line(
            {
                "ok": False,
                "error": "--create-plan-checkout needs a plan and an access token",
                "error_code": "missing_plan_checkout_args",
            },
            args,
        )
        return
    country = (
        str(getattr(args, "checkout_country", None) or getattr(args, "target_country", None) or "US").strip().upper()
    )
    try:
        result = lm.create_plan_checkout(
            plan=plan,
            access_token=token,
            country=country,
            promo=bool(getattr(args, "plan_promo", False)),
            account_id=ctx["account_id"],
            cookie_header=ctx["cookie_header"],
            device_id=ctx["device_id"],
            fingerprint_profile=ctx["fingerprint_profile"],
            proxy=ctx["proxy"],
            timeout=ctx["timeout"],
        )
    except lm.ProtocolPaymentError as exc:
        result = {"ok": False, "state": "failed", "error": str(exc), "error_code": exc.error_code}
    _emit_product_line(result, args)
