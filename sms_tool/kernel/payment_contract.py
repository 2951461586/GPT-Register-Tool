"""Canonical payment-method catalog, stage vocabulary, and pure method-config merger.

Layer-5 pure-stdlib leaf shared by ``config/``, ``store/``, ``proxy/``, and
``payment/``. Owning these definitions here lets config validation, storage
normalization, and proxy census consume the single source of truth without
importing the payment workflow package.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, TypedDict


CATALOG_SCHEMA = "payment_methods.v1"

_COUNTRY_CODE_RE = re.compile(r"^[A-Z]{2}$")


def _country_code_tuple(value: Any, *, owner: str) -> tuple[str, ...]:
    """Normalize an optional country-code allowlist from the catalog JSON.

    Entries may be plain ISO codes or ``{"code": "JP", "label": ...}`` objects
    (the desktop display shape); only the code is kept.  Codes are uppercased
    and must be 2-letter ISO country codes; anything else is a catalog error
    naming the owning method id (or the top-level default).
    """
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"payment catalog country list for {owner} must be an array")
    codes: list[str] = []
    for item in value:
        raw_code = item.get("code") if isinstance(item, Mapping) else item
        code = str(raw_code or "").strip().upper()
        if not _COUNTRY_CODE_RE.fullmatch(code):
            raise ValueError(f"invalid country code {item!r} in payment catalog for {owner}")
        codes.append(code)
    return tuple(dict.fromkeys(codes))


@dataclass(frozen=True)
class PaymentMethodDefinition:
    key: str
    label: str
    registration_label: str
    country: str
    currency: str
    adapter: str
    stripe_type: str = ""
    payment_locale: str = "en"
    flow_profile: str = "protocol_redirect"
    stages: tuple[str, ...] = ("auth_gate", "checkout", "artifact")
    artifact_kind: str = "url"
    artifact_validator: str = "http_url"
    probe_output_kind: str = "capability"
    reconciliation_policy: str = "artifact"
    side_effect_stage: str = "confirm"
    provider: str = ""
    redirect_hosts: tuple[str, ...] = ()
    transport: str = ""
    release_tier: str = "production"
    script: str = ""
    aliases: tuple[str, ...] = ()
    batch_enabled: bool = True
    registration_enabled: bool = True
    # Optional stage-country allowlists.  A non-empty per-method list overrides
    # the top-level catalog default; when neither is present these are empty.
    checkout_countries: tuple[str, ...] = ()
    approve_countries: tuple[str, ...] = ()
    stage_countries: tuple[str, ...] = ()


@dataclass(frozen=True)
class PaymentMethodCatalog:
    schema: str
    default_method: str
    methods: Mapping[str, PaymentMethodDefinition]
    aliases: Mapping[str, str]
    checkout_countries: tuple[str, ...] = ()
    approve_countries: tuple[str, ...] = ()
    stage_countries: tuple[str, ...] = ()

    def normalize(self, value: Any, *, default_for_blank: bool = True) -> str:
        raw = str(value or "").strip().lower().replace(" ", "_")
        if not raw:
            return self.default_method if default_for_blank else ""
        normalized = self.aliases.get(raw, raw)
        return normalized if normalized in self.methods else ""


def catalog_path() -> Path:
    """``payment_methods.json`` lives at the **repo root**, not next to this module."""
    return Path(__file__).resolve().parent.parent.parent / "payment_methods.json"


@lru_cache(maxsize=1)
def load_payment_catalog(path: str | Path | None = None) -> PaymentMethodCatalog:
    source = Path(path).resolve() if path else catalog_path()
    raw = json.loads(source.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict) or raw.get("schema") != CATALOG_SCHEMA:
        raise ValueError(f"unsupported payment catalog schema: {raw.get('schema') if isinstance(raw, dict) else ''}")
    entries = raw.get("methods")
    if not isinstance(entries, list) or not entries:
        raise ValueError("payment catalog methods must be a non-empty array")
    default_checkout_countries = _country_code_tuple(
        raw.get("checkout_countries"), owner="catalog default checkout_countries"
    )
    default_approve_countries = _country_code_tuple(
        raw.get("approve_countries"), owner="catalog default approve_countries"
    )
    default_stage_countries = _country_code_tuple(raw.get("stage_countries"), owner="catalog default stage_countries")
    methods: dict[str, PaymentMethodDefinition] = {}
    aliases: dict[str, str] = {}
    for index, item in enumerate(entries):
        if not isinstance(item, dict):
            raise ValueError(f"payment catalog methods[{index}] must be an object")
        key = str(item.get("id") or "").strip().lower()
        if not key or key in methods:
            raise ValueError(f"invalid or duplicate payment method id: {key}")
        method_checkout_countries = _country_code_tuple(item.get("checkout_countries"), owner=f"payment method {key}")
        method_approve_countries = _country_code_tuple(item.get("approve_countries"), owner=f"payment method {key}")
        definition = PaymentMethodDefinition(
            key=key,
            label=str(item.get("display_name") or key),
            registration_label=str(item.get("registration_display_name") or item.get("display_name") or key),
            country=str(item.get("country") or "").upper(),
            currency=str(item.get("currency") or "").upper(),
            adapter=str(item.get("adapter") or "").strip(),
            stripe_type=str(item.get("stripe_type") or key).strip().lower(),
            payment_locale=str(item.get("payment_locale") or "en").strip(),
            flow_profile=str(item.get("flow_profile") or "protocol_redirect").strip(),
            stages=tuple(
                str(stage or "").strip().lower()
                for stage in item.get("stages") or ("auth_gate", "checkout", "artifact")
            ),
            artifact_kind=str(item.get("artifact_kind") or "url").strip(),
            artifact_validator=str(item.get("artifact_validator") or "http_url").strip().lower(),
            probe_output_kind=str(item.get("probe_output_kind") or "capability").strip().lower(),
            reconciliation_policy=str(item.get("reconciliation_policy") or "artifact").strip().lower(),
            side_effect_stage=str(item.get("side_effect_stage") or "confirm").strip(),
            provider=str(item.get("provider") or "").strip(),
            redirect_hosts=tuple(str(host or "").strip().lower() for host in item.get("redirect_hosts") or ()),
            transport=str(item.get("transport") or "").strip(),
            release_tier=str(item.get("release_tier") or "production").strip().lower(),
            script=str(item.get("script") or "").strip(),
            aliases=tuple(str(alias).strip().lower().replace(" ", "_") for alias in item.get("aliases") or ()),
            batch_enabled=bool(item.get("batch_enabled", True)),
            registration_enabled=bool(item.get("registration_enabled", True)),
            checkout_countries=method_checkout_countries or default_checkout_countries,
            approve_countries=method_approve_countries or default_approve_countries,
        )
        if (
            len(definition.country) != 2
            or len(definition.currency) != 3
            or not definition.adapter
            or not definition.stripe_type
            or not definition.stages
            or definition.artifact_kind not in {"url", "url_or_qr", "completion"}
            or definition.artifact_validator
            not in {"http_url", "paypal_ba_url", "url_or_qr", "completion", "provider_redirect", "checkout_url"}
            or definition.probe_output_kind not in {"capability", "availability", "provider_redirect"}
            or definition.reconciliation_policy not in {"artifact", "paypal_return", "provider_status", "none"}
            or definition.release_tier not in {"production", "canary", "offline"}
        ):
            raise ValueError(f"invalid payment catalog definition: {key}")
        methods[key] = definition
        aliases[key] = key
        for alias in definition.aliases:
            if alias in aliases and aliases[alias] != key:
                raise ValueError(f"duplicate payment method alias: {alias}")
            aliases[alias] = key
    default_method = str(raw.get("default_method") or "").strip().lower()
    if default_method not in methods:
        raise ValueError(f"payment catalog default method is invalid: {default_method}")
    return PaymentMethodCatalog(
        schema=CATALOG_SCHEMA,
        default_method=default_method,
        methods=MappingProxyType(methods),
        aliases=MappingProxyType(aliases),
        checkout_countries=default_checkout_countries,
        approve_countries=default_approve_countries,
        stage_countries=default_stage_countries,
    )


def normalize_payment_method(value: Any, *, default_for_blank: bool = True) -> str:
    return load_payment_catalog().normalize(value, default_for_blank=default_for_blank)


if TYPE_CHECKING:  # pragma: no cover - lazily provided by __getattr__
    PAYMENT_CATALOG: PaymentMethodCatalog
    PAYMENT_METHODS: Mapping[str, PaymentMethodDefinition]


def __getattr__(name: str) -> Any:
    if name == "PAYMENT_CATALOG":
        return load_payment_catalog()
    if name == "PAYMENT_METHODS":
        return load_payment_catalog().methods
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


class PaymentStage(str, Enum):
    AUTH_GATE = "auth_gate"
    CHECKOUT = "checkout"
    PROMOTION = "promotion"
    STRIPE_INIT = "stripe_init"
    PAYMENT_METHOD = "payment_method"
    CONFIRM = "confirm"
    APPROVE = "approve"
    REDIRECT = "redirect"
    POLL = "poll"
    ARTIFACT = "artifact"


STAGE_ORDER = tuple(stage.value for stage in PaymentStage)

STAGE_ALIASES = {
    "authentication": PaymentStage.AUTH_GATE.value,
    "jit": PaymentStage.AUTH_GATE.value,
    "jit_auth": PaymentStage.AUTH_GATE.value,
    "update": PaymentStage.PROMOTION.value,
    "promotion_update": PaymentStage.PROMOTION.value,
    "provider": PaymentStage.STRIPE_INIT.value,
    "stripe": PaymentStage.STRIPE_INIT.value,
    "taxes": PaymentStage.STRIPE_INIT.value,
    "resolve": PaymentStage.STRIPE_INIT.value,
    "pm": PaymentStage.PAYMENT_METHOD.value,
    "custom_capability": PaymentStage.PAYMENT_METHOD.value,
    "confirmation": PaymentStage.CONFIRM.value,
    "start": PaymentStage.CONFIRM.value,
    "final_review": PaymentStage.APPROVE.value,
    "follow_redirect": PaymentStage.REDIRECT.value,
    "provider_redirect": PaymentStage.REDIRECT.value,
    "extract": PaymentStage.ARTIFACT.value,
    "extracting": PaymentStage.ARTIFACT.value,
}


def normalize_payment_stage(value: Any) -> str:
    raw = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if not raw:
        return ""
    return STAGE_ALIASES.get(raw, raw if raw in STAGE_ORDER else "")


PAYMENT_LEGACY_POOL_KEYS: dict[str, tuple[str, ...]] = {
    PaymentStage.AUTH_GATE.value: ("auth_gate_proxy_pool", "checkout_proxy_pool"),
    PaymentStage.CHECKOUT.value: ("checkout_proxy_pool",),
    PaymentStage.PROMOTION.value: ("promotion_proxy_pool", "approve_proxy_pool"),
    PaymentStage.STRIPE_INIT.value: ("stripe_init_proxy_pool", "provider_proxy_pool", "checkout_proxy_pool"),
    PaymentStage.PAYMENT_METHOD.value: ("payment_method_proxy_pool", "provider_proxy_pool", "checkout_proxy_pool"),
    PaymentStage.CONFIRM.value: ("confirm_proxy_pool", "provider_proxy_pool", "checkout_proxy_pool"),
    PaymentStage.APPROVE.value: ("approve_proxy_pool",),
    PaymentStage.REDIRECT.value: ("redirect_proxy_pool", "provider_proxy_pool", "checkout_proxy_pool"),
    PaymentStage.POLL.value: ("poll_proxy_pool", "provider_proxy_pool", "checkout_proxy_pool"),
    PaymentStage.ARTIFACT.value: ("artifact_proxy_pool", "redirect_proxy_pool", "checkout_proxy_pool"),
}


def method_payment_config(config: Mapping[str, Any], payment_method: Any) -> dict[str, Any]:
    method = normalize_payment_method(payment_method, default_for_blank=False)
    _raw_legacy: object = config.get(method)
    legacy: Mapping = _raw_legacy if isinstance(_raw_legacy, Mapping) else {}
    _raw_protocol: object = config.get("protocol_payments")
    protocol: Mapping = _raw_protocol if isinstance(_raw_protocol, Mapping) else {}
    _raw_methods: object = protocol.get("methods")
    methods: Mapping = _raw_methods if isinstance(_raw_methods, Mapping) else {}
    _raw_canonical: object = methods.get(method)
    canonical: Mapping = _raw_canonical if isinstance(_raw_canonical, Mapping) else {}
    merged = {**dict(legacy), **dict(canonical)}
    routing_keys = ("stage_proxies", "stage_proxy_pools", "stage_routes", "stage_proxy_countries")
    canonical_owns_routing = any(isinstance(canonical.get(key), Mapping) for key in routing_keys)
    for key in ("stage_proxies", "stage_proxy_pools", "stage_routes"):
        _raw_old: object = legacy.get(key)
        old: Mapping = _raw_old if isinstance(_raw_old, Mapping) else {}
        _raw_new: object = canonical.get(key)
        new: Mapping = _raw_new if isinstance(_raw_new, Mapping) else {}
        if canonical_owns_routing:
            merged[key] = dict(new)
        elif old:
            merged[key] = dict(old)
    legacy_countries = legacy.get("stage_proxy_countries")
    canonical_countries = canonical.get("stage_proxy_countries")
    if canonical_owns_routing:
        merged["stage_proxy_countries"] = dict(canonical_countries) if isinstance(canonical_countries, Mapping) else {}
    elif isinstance(legacy_countries, Mapping):
        merged["stage_proxy_countries"] = dict(legacy_countries)
    return merged


# ─── Canonical market & currency catalog (single source of truth) ───────────

BILLING_REGIONS: tuple[tuple[str, str, str, str, str], ...] = (
    ("US", "美国", "USD", "en-US", "America/New_York"),
    ("PH", "菲律宾", "PHP", "en-PH", "Asia/Manila"),
    ("CL", "智利", "CLP", "es-CL", "America/Santiago"),
    ("EG", "埃及", "EGP", "ar-EG", "Africa/Cairo"),
    ("JP", "日本", "JPY", "ja-JP", "Asia/Tokyo"),
    ("GB", "英国", "GBP", "en-GB", "Europe/London"),
    ("TR", "土耳其", "TRY", "tr-TR", "Europe/Istanbul"),
    ("BR", "巴西", "BRL", "pt-BR", "America/Sao_Paulo"),
    ("MX", "墨西哥", "MXN", "es-MX", "America/Mexico_City"),
    ("IN", "印度", "INR", "en-IN", "Asia/Kolkata"),
    ("ID", "印尼", "IDR", "id-ID", "Asia/Jakarta"),
    ("VN", "越南", "VND", "vi-VN", "Asia/Ho_Chi_Minh"),
    ("TH", "泰国", "THB", "th-TH", "Asia/Bangkok"),
    ("MY", "马来西亚", "MYR", "en-MY", "Asia/Kuala_Lumpur"),
    ("SG", "新加坡", "SGD", "en-SG", "Asia/Singapore"),
    ("KR", "韩国", "KRW", "ko-KR", "Asia/Seoul"),
    ("AU", "澳大利亚", "AUD", "en-AU", "Australia/Sydney"),
    ("CA", "加拿大", "CAD", "en-CA", "America/Toronto"),
    ("DE", "德国", "EUR", "de-DE", "Europe/Berlin"),
    ("NL", "荷兰", "EUR", "nl-NL", "Europe/Amsterdam"),
    ("PL", "波兰", "PLN", "pl-PL", "Europe/Warsaw"),
    ("AR", "阿根廷", "ARS", "es-AR", "America/Argentina/Buenos_Aires"),
    ("SA", "沙特", "SAR", "ar-SA", "Asia/Riyadh"),
    ("AE", "阿联酋", "AED", "en-AE", "Asia/Dubai"),
    ("ZA", "南非", "ZAR", "en-ZA", "Africa/Johannesburg"),
)

#: Five additional Stripe/checkout markets outside the 25-region card-billing
#: catalog.  Tuple shape: ``(country, currency, browser_locale, browser_timezone)``.
EXTRA_MARKET_PROFILES: tuple[tuple[str, str, str, str], ...] = (
    ("IE", "EUR", "en-IE", "Europe/Dublin"),
    ("FR", "EUR", "fr-FR", "Europe/Paris"),
    ("CH", "CHF", "de-CH", "Europe/Zurich"),
    ("ES", "EUR", "es-ES", "Europe/Madrid"),
    ("NZ", "NZD", "en-NZ", "Pacific/Auckland"),
)

#: Canonical 30-country billing currency table derived from ``BILLING_REGIONS``
#: plus ``EXTRA_MARKET_PROFILES`` so ``payment.wire.CURRENCY_MAP``,
#: ``payment.protocol_codec.BILLING_REGIONS``, and
#: ``payment.checkout_contract.COUNTRY_BROWSER_PROFILES`` share one owner.
MARKET_CURRENCY_MAP: Mapping[str, str] = MappingProxyType(
    {
        **{code: currency for code, _name, currency, _locale, _tz in BILLING_REGIONS},
        **{code: currency for code, currency, _locale, _tz in EXTRA_MARKET_PROFILES},
    }
)


# ─── Shared payment result contracts (consumed by operation_journal & payment)


class PaymentTerminalState(str, Enum):
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"
    TIMED_OUT = "timed_out"


class PaymentResultDict(TypedDict, total=False):
    ok: bool
    status: str
    payment_method: str
    operation: str
    error: str
    error_code: str
    error_stage: str
    retryable: bool
    side_effect_started: bool
    requires_reconciliation: bool
    url: str
    operation_id: str
    idempotency_key_hash: str


@dataclass(frozen=True)
class PaymentError:
    code: str = ""
    stage: str = ""
    message: str = ""
    retryable: bool = False


@dataclass(frozen=True)
class StageOutcome:
    status: str
    side_effect_started: bool = False
    requires_reconciliation: bool = False


_SIDE_EFFECT_STAGES = {
    "approve",
    "approval",
    "confirm",
    "confirmation",
    "payment_confirm",
    "payment_submit",
    "provider_redirect",
    "redirect",
    "redirect_follow",
    "follow_redirect",
    "poll",
    "blik_submit",
    "blik_confirm",
}
_IN_FLIGHT_STATUSES = {
    "submitted",
    "processing",
    "requires_action",
    "awaiting_confirmation",
}


def as_bool(value: Any) -> bool | None:
    """Tolerant boolean parse for config / CLI / adapter values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in {0, 1}:
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y"}:
            return True
        if normalized in {"0", "false", "no", "n"}:
            return False
    return None


_as_bool = as_bool


def _normalized(value: Any) -> str:
    return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")


@dataclass(frozen=True)
class PaymentResult:
    ok: bool
    status: str
    payment_method: str
    operation: str
    error: PaymentError
    outcome: StageOutcome
    url: str = ""
    extra: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))

    @classmethod
    def from_mapping(
        cls,
        value: Mapping[str, Any] | None,
        *,
        payment_method: str = "",
        operation: str = "extract_link",
        terminal_state: str = "",
    ) -> "PaymentResult":
        raw = dict(value or {})
        ok = _as_bool(raw.get("ok")) is True
        status = _normalized(raw.get("status") or terminal_state)
        if not status:
            status = PaymentTerminalState.COMPLETED.value if ok else PaymentTerminalState.FAILED.value

        method = str(raw.get("payment_method") or payment_method or "").strip()
        operation_name = str(raw.get("operation") or operation or "extract_link").strip()
        error_stage = _normalized(raw.get("error_stage") or raw.get("stage") or raw.get("failed_step"))
        reconciliation = _as_bool(raw.get("requires_reconciliation")) is True or status == "unknown"

        explicit_side_effect = _as_bool(raw.get("side_effect_started"))
        inferred_side_effect = error_stage in _SIDE_EFFECT_STAGES or (
            operation_name == "execute_payment" and (ok or status in _IN_FLIGHT_STATUSES)
        )
        side_effect_started = bool(explicit_side_effect) if explicit_side_effect is not None else inferred_side_effect
        side_effect_started = side_effect_started or reconciliation

        retryable = _as_bool(raw.get("retryable")) is True
        if ok or side_effect_started or reconciliation or status in {"unknown", "cancelled", "completed"}:
            retryable = False

        default_error_code = {
            "cancelled": "payment_link_cancelled",
            "unknown": "payment_outcome_unknown",
            "timed_out": "payment_link_timed_out",
        }.get(status, "payment_link_extraction_failed")
        if not raw and not ok:
            default_error_code = "invalid_adapter_result"
        default_stage = "adapter_contract" if not raw and not ok else (error_stage or "adapter")
        error = PaymentError(
            code=str(raw.get("error_code") or ("" if ok else default_error_code)).strip(),
            stage="" if ok else default_stage,
            message=str(raw.get("error") or ("" if ok else "payment-link extraction failed")).strip(),
            retryable=retryable,
        )
        outcome = StageOutcome(
            status=status,
            side_effect_started=side_effect_started,
            requires_reconciliation=reconciliation,
        )
        known = {
            "ok",
            "status",
            "payment_method",
            "operation",
            "error",
            "error_code",
            "error_stage",
            "retryable",
            "side_effect_started",
            "requires_reconciliation",
            "url",
        }
        extras = MappingProxyType({key: item for key, item in raw.items() if key not in known})
        return cls(
            ok=ok,
            status=status,
            payment_method=method,
            operation=operation_name,
            error=error,
            outcome=outcome,
            url=str(raw.get("url") or "").strip(),
            extra=extras,
        )

    def to_dict(self) -> PaymentResultDict:
        result: dict[str, Any] = dict(self.extra)
        result.update(
            {
                "ok": self.ok,
                "status": self.outcome.status,
                "payment_method": self.payment_method,
                "operation": self.operation,
                "error": self.error.message,
                "error_code": self.error.code,
                "error_stage": self.error.stage,
                "retryable": self.error.retryable,
                "side_effect_started": self.outcome.side_effect_started,
                "requires_reconciliation": self.outcome.requires_reconciliation,
                "url": self.url,
            }
        )
        return result  # type: ignore[return-value]


__all__ = [
    "BILLING_REGIONS",
    "CATALOG_SCHEMA",
    "EXTRA_MARKET_PROFILES",
    "MARKET_CURRENCY_MAP",
    "PAYMENT_CATALOG",
    "PAYMENT_LEGACY_POOL_KEYS",
    "PAYMENT_METHODS",
    "PaymentError",
    "PaymentMethodCatalog",
    "PaymentMethodDefinition",
    "PaymentResult",
    "PaymentResultDict",
    "PaymentStage",
    "PaymentTerminalState",
    "STAGE_ALIASES",
    "STAGE_ORDER",
    "StageOutcome",
    "as_bool",
    "catalog_path",
    "load_payment_catalog",
    "method_payment_config",
    "normalize_payment_method",
    "normalize_payment_stage",
]
