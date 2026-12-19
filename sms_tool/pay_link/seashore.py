"""Seashore (seashore.lol) publisher API adapter: CDK login + one-stop tasks.

Seashore is a UPI scan task exchange, **not** the ``/api/v1/extract`` paylink
server contract this repo's ``extract_server`` adapter speaks.  A publisher
signs in with a CDK and submits Access Tokens; the platform chains the checkout
itself and dispatches workers to scan the UPI QR.

Publisher (PBK-/YTL-) CDKs — read from the published front-end bundle (2026-12):

    POST {api_base}/api/publisher/cdk/session   {code, turnstile_token}
    GET  {api_base}/api/publisher/me            Authorization: Bearer <token>
    POST {api_base}/api/publisher/onestop/submit {tokens: [...]}
    GET  {api_base}/api/publisher/onestop/tasks

Login is guarded by Cloudflare Turnstile on the site: pass a solved token via
``SEASHORE_TURNSTILE_TOKEN`` / ``turnstile_token`` or the login answers
``turnstile_required`` and this adapter reports ``seashore_turnstile_required``.
Task statuses: ``waiting_chain``, ``buying``, ``paying``, ``verifying``,
``pay_ok``, ``chain_failed_1``, ``chain_failed_2``, ``pay_failed``,
``cancelled``.

TEAM CDKs (``TEAM-`` prefix, officially documented at
https://seashore.lol/team-api) are a different kind: the CDK itself is the
``Authorization: Bearer`` credential and there is **no** session exchange and no
Turnstile.  They open ChatGPT Team directly (no payment link), so they are not
routed through ``extract_link_via_seashore``:

    GET  {api_base}/api/publisher/me              (quota + card_pool)
    POST {api_base}/api/publisher/team/tasks      {access_token} | {access_tokens: [...]}
    GET  {api_base}/api/publisher/team/tasks
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from .base import _LOGGER, _as_bool, _config_data, _protocol_cfg, _redact_sensitive_text, safe_int

DEFAULT_SEASHORE_API_BASE = "https://seashore.lol"
DEFAULT_SEASHORE_TIMEOUT_SECONDS = 30
DEFAULT_SEASHORE_WAIT_SECONDS = 180
DEFAULT_SEASHORE_POLL_INTERVAL_SECONDS = 5.0

#: TEAM CDKs carry this prefix; they authenticate with the CDK itself
#: (Authorization: Bearer TEAM-...) and use the /team/* namespace.
TEAM_CDK_PREFIX = "TEAM-"


def seashore_cdk_kind(cdk: Any) -> str:
    """``team`` for TEAM- CDKs (no session login); ``""`` otherwise."""
    return "team" if str(cdk or "").strip().upper().startswith(TEAM_CDK_PREFIX) else ""


#: Statuses whose task will never change again.
TERMINAL_TASK_STATUSES: frozenset[str] = frozenset(
    {"pay_ok", "pay_failed", "chain_failed_1", "chain_failed_2", "cancelled"}
)

_SERVER_CODE_ERRORS: dict[str, tuple[str, str, bool]] = {
    # server code -> (error_code, error_stage, retryable)
    "invalid_cdk": ("seashore_auth_failed", "seashore_auth", False),
    "cdk_disabled": ("seashore_auth_failed", "seashore_auth", False),
    "cdk_kind_mismatch": ("seashore_auth_failed", "seashore_auth", False),
    "invalid_kind": ("seashore_auth_failed", "seashore_auth", False),
    "turnstile_required": ("seashore_turnstile_required", "seashore_auth", False),
    "turnstile_expired": ("seashore_turnstile_required", "seashore_auth", False),
    "turnstile_invalid": ("seashore_turnstile_required", "seashore_auth", False),
    "turnstile_failed": ("seashore_turnstile_required", "seashore_auth", False),
    "turnstile_error": ("seashore_turnstile_required", "seashore_auth", True),
    "rate_limited": ("seashore_rate_limited", "seashore_request", True),
    "unauthorized": ("seashore_auth_failed", "seashore_auth", False),
    "card_pool_full": ("seashore_rejected", "seashore_request", True),
    "cdk_exhausted": ("seashore_rejected", "seashore_request", False),
    "insufficient_uses": ("seashore_rejected", "seashore_request", False),
    "submissions_paused": ("seashore_rejected", "seashore_request", True),
    "outside_submit_window": ("seashore_rejected", "seashore_request", True),
}

_SESSION_LOCAL = threading.local()


@dataclass(frozen=True)
class SeashoreConfig:
    """Resolved runtime configuration for the Seashore publisher API."""

    api_base: str = DEFAULT_SEASHORE_API_BASE
    cdk: str = ""
    turnstile_token: str = ""
    timeout_seconds: int = DEFAULT_SEASHORE_TIMEOUT_SECONDS
    enabled: bool = False
    methods: tuple[str, ...] = ()
    wait_seconds: int = DEFAULT_SEASHORE_WAIT_SECONDS
    poll_interval_seconds: float = DEFAULT_SEASHORE_POLL_INTERVAL_SECONDS

    @property
    def configured(self) -> bool:
        return bool(self.cdk)

    @property
    def is_team(self) -> bool:
        return seashore_cdk_kind(self.cdk) == "team"

    def applies_to(self, payment_method: str) -> bool:
        """Whether this provider owns ``payment_method`` (only when enabled)."""
        if not self.enabled or self.is_team:
            return False
        normalized = str(payment_method or "").strip().lower()
        if not normalized:
            return False
        return not self.methods or normalized in self.methods

    def url(self, path: str) -> str:
        base = self.api_base.rstrip("/")
        suffix = path if path.startswith("/") else f"/{path}"
        return f"{base}{suffix}"


def _http_session() -> requests.Session:
    session = getattr(_SESSION_LOCAL, "session", None)
    if isinstance(session, requests.Session):
        return session
    created = requests.Session()
    adapter = HTTPAdapter(pool_connections=4, pool_maxsize=8)
    created.mount("https://", adapter)
    created.mount("http://", adapter)
    _SESSION_LOCAL.session = created
    return created


def _validate_api_base(api_base: str) -> bool:
    try:
        parsed = urlparse(api_base)
    except ValueError:
        return False
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _safe_float(value: Any, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed > 0 else default


def resolve_seashore_config(
    runtime_config: Mapping[str, Any] | None = None,
    *,
    options: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> SeashoreConfig:
    """Resolve Seashore settings: options > env > ``protocol_payments.seashore_server``."""
    env = os.environ if environ is None else environ
    opts = options if isinstance(options, Mapping) else {}
    proto = _protocol_cfg(_config_data(runtime_config) if runtime_config is not None else None)
    raw_cfg: object = proto.get("seashore_server")
    cfg: Mapping[str, Any] = raw_cfg if isinstance(raw_cfg, Mapping) else {}

    api_base = (
        str(opts.get("seashore_api_base") or env.get("SEASHORE_API_BASE") or cfg.get("api_base") or "")
        .strip()
        .rstrip("/")
    )
    cdk = str(opts.get("seashore_cdk") or env.get("SEASHORE_CDK") or cfg.get("cdk") or "").strip()
    turnstile_token = str(
        opts.get("seashore_turnstile_token") or env.get("SEASHORE_TURNSTILE_TOKEN") or cfg.get("turnstile_token") or ""
    ).strip()
    timeout_seconds = max(
        5,
        safe_int(
            opts.get("seashore_timeout")
            or env.get("SEASHORE_TIMEOUT")
            or cfg.get("timeout_seconds")
            or DEFAULT_SEASHORE_TIMEOUT_SECONDS,
            DEFAULT_SEASHORE_TIMEOUT_SECONDS,
        ),
    )
    raw_enabled = (
        opts.get("seashore_enabled")
        if "seashore_enabled" in opts
        else (env.get("SEASHORE_ENABLED") if "SEASHORE_ENABLED" in env else cfg.get("enabled"))
    )
    enabled = bool(_as_bool(raw_enabled))
    raw_methods = opts.get("seashore_methods") if "seashore_methods" in opts else cfg.get("methods")
    if isinstance(raw_methods, str):
        method_items = [part.strip().lower() for part in raw_methods.replace(";", ",").split(",")]
    elif isinstance(raw_methods, (list, tuple, set)):
        method_items = [str(item or "").strip().lower() for item in raw_methods]
    else:
        method_items = []
    methods = tuple(item for item in method_items if item)
    wait_seconds = max(
        0,
        safe_int(
            opts.get("seashore_wait_seconds") or env.get("SEASHORE_WAIT_SECONDS") or cfg.get("wait_seconds"),
            int(DEFAULT_SEASHORE_WAIT_SECONDS),
        ),
    )
    poll_interval_seconds = _safe_float(
        opts.get("seashore_poll_interval_seconds")
        or env.get("SEASHORE_POLL_INTERVAL_SECONDS")
        or cfg.get("poll_interval_seconds"),
        DEFAULT_SEASHORE_POLL_INTERVAL_SECONDS,
    )
    return SeashoreConfig(
        api_base=api_base or DEFAULT_SEASHORE_API_BASE,
        cdk=cdk,
        turnstile_token=turnstile_token,
        timeout_seconds=timeout_seconds,
        enabled=enabled,
        methods=methods,
        wait_seconds=wait_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )


def _scrub(text: str, *, cdk: str = "", token: str = "") -> str:
    cleaned = str(text or "")
    for secret in (cdk, token):
        if secret and secret in cleaned:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    return _redact_sensitive_text(cleaned)


def _failure(
    code: str,
    stage: str,
    error: str,
    *,
    retryable: bool,
    operation: str,
    status_code: int = 0,
    server_code: str = "",
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "ok": False,
        "status": "failed",
        "operation": operation,
        "source": "seashore",
        "error": error,
        "error_code": code,
        "error_stage": stage,
        "retryable": retryable,
    }
    if status_code:
        result["status_code"] = status_code
    if server_code:
        result["server_code"] = server_code
    return result


def _parse_body(body: Any) -> tuple[dict[str, Any], str]:
    """Return ``(parsed_json_object, raw_text)`` for a str/dict/JSON response body."""
    if isinstance(body, Mapping):
        return dict(body), ""
    raw = str(body or "")
    if not raw.strip():
        return {}, ""
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}, raw
    return (dict(parsed) if isinstance(parsed, Mapping) else {}), raw


def _call(
    method: str,
    url: str,
    *,
    config: SeashoreConfig,
    payload: Mapping[str, Any] | None = None,
    token: str = "",
    transport: Callable[..., tuple[int, Any]] | None = None,
) -> tuple[int, Any] | dict[str, Any]:
    """One HTTP round trip; returns ``(status, body)`` or a failure dict."""
    headers = {"Accept": "application/json"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        if transport is not None:
            status_code, body = transport(method, url, payload, headers, config.timeout_seconds)
            return safe_int(status_code, 0), body
        session = _http_session()
        response = (
            session.request(
                method,
                url,
                json=dict(payload) if payload is not None else None,
                headers=headers,
                timeout=config.timeout_seconds,
            )
            if payload is not None
            else session.request(method, url, headers=headers, timeout=config.timeout_seconds)
        )
        try:
            body = response.json()
        except ValueError:
            body = response.text
        return int(response.status_code), body
    except (requests.Timeout, TimeoutError) as exc:
        return _failure(
            "seashore_timeout",
            "seashore_request",
            f"seashore request timed out after {config.timeout_seconds}s"
            + (f": {_scrub(str(exc), cdk=config.cdk, token=token)}" if str(exc) else ""),
            retryable=True,
            operation="seashore_request",
        )
    except (requests.RequestException, OSError) as exc:
        message = _scrub(str(exc), cdk=config.cdk, token=token)
        _LOGGER.warning("seashore transport error: %s", message)
        return _failure(
            "seashore_transport_error",
            "seashore_request",
            f"seashore request failed: {message or type(exc).__name__}",
            retryable=True,
            operation="seashore_request",
        )


def _classify_http_failure(
    status_code: int,
    body: Any,
    *,
    config: SeashoreConfig,
    token: str,
    operation: str,
) -> dict[str, Any]:
    parsed, raw = _parse_body(body)
    server_code = str(parsed.get("code") or "").strip()
    detail = str(parsed.get("error") or parsed.get("message") or parsed.get("detail") or "").strip() or raw.strip()
    message = _scrub(detail, cdk=config.cdk, token=token)
    mapped = _SERVER_CODE_ERRORS.get(server_code)
    if mapped is not None:
        code, stage, retryable = mapped
        return _failure(
            code,
            stage,
            message or server_code,
            retryable=retryable,
            operation=operation,
            status_code=status_code,
            server_code=server_code,
        )
    if status_code in {401, 403}:
        return _failure(
            "seashore_auth_failed",
            "seashore_auth",
            f"seashore rejected the CDK (HTTP {status_code})" + (f": {message}" if message else ""),
            retryable=False,
            operation=operation,
            status_code=status_code,
            server_code=server_code,
        )
    if status_code == 429:
        return _failure(
            "seashore_rate_limited",
            "seashore_request",
            message or "seashore rate limited (HTTP 429)",
            retryable=True,
            operation=operation,
            status_code=status_code,
            server_code=server_code,
        )
    if 500 <= status_code <= 599:
        return _failure(
            "seashore_unavailable",
            "seashore_request",
            f"seashore returned HTTP {status_code}" + (f": {message}" if message else ""),
            retryable=True,
            operation=operation,
            status_code=status_code,
            server_code=server_code,
        )
    return _failure(
        "seashore_http_error",
        "seashore_request",
        f"seashore returned HTTP {status_code}" + (f": {message}" if message else ""),
        retryable=False,
        operation=operation,
        status_code=status_code,
        server_code=server_code,
    )


def _quota_from(payload: Mapping[str, Any]) -> dict[str, Any]:
    quota = {
        "kind": str(payload.get("kind") or "").strip(),
        "code": str(payload.get("code") or "").strip(),
        "remaining_uses": safe_int(payload.get("remaining_uses"), 0),
        "uses_total": safe_int(payload.get("uses_total"), 0),
        "uses_used": safe_int(payload.get("uses_used"), 0),
        "uses_held": safe_int(payload.get("uses_held"), 0),
        "uses_consumed": safe_int(payload.get("uses_consumed"), 0),
        "success_count": safe_int(payload.get("success_count"), 0),
        "failed_count": safe_int(payload.get("failed_count"), 0),
    }
    pool = payload.get("card_pool")
    if isinstance(pool, Mapping):
        quota["card_pool"] = {
            "available_cards": safe_int(pool.get("available_cards"), 0),
            "queued_tasks": safe_int(pool.get("queued_tasks"), 0),
            "available_slots": safe_int(pool.get("available_slots"), 0),
        }
    return quota


def seashore_login(
    *,
    runtime_config: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    config: SeashoreConfig | None = None,
    transport: Callable[..., tuple[int, Any]] | None = None,
) -> dict[str, Any]:
    """Exchange the CDK for a publisher session token (``/publisher/cdk/session``)."""
    cfg = config if config is not None else resolve_seashore_config(runtime_config, options=options)
    if not cfg.configured:
        return _failure(
            "seashore_not_configured",
            "seashore_config",
            "seashore requires a CDK (SEASHORE_CDK or protocol_payments.seashore_server.cdk)",
            retryable=False,
            operation="seashore_login",
        )
    if not _validate_api_base(cfg.api_base):
        return _failure(
            "seashore_invalid_url",
            "seashore_config",
            "seashore api_base must be an http:// or https:// URL",
            retryable=False,
            operation="seashore_login",
        )
    if cfg.is_team:
        # TEAM CDKs (TEAM-...) put the CDK itself in Authorization: Bearer —
        # no session exchange and no Turnstile (https://seashore.lol/team-api).
        return {
            "ok": True,
            "status": "completed",
            "operation": "seashore_login",
            "source": "seashore",
            "status_code": 0,
            "token": cfg.cdk,
            "kind": "team",
            "quota": {},
        }
    outcome = _call(
        "POST",
        cfg.url("/api/publisher/cdk/session"),
        config=cfg,
        payload={"code": cfg.cdk, "turnstile_token": cfg.turnstile_token},
        transport=transport,
    )
    if isinstance(outcome, dict):
        return outcome
    status_code, body = outcome
    if status_code >= 400:
        return _classify_http_failure(status_code, body, config=cfg, token="", operation="seashore_login")
    parsed, raw = _parse_body(body)
    token = str(parsed.get("token") or "").strip()
    if not token:
        return _failure(
            "seashore_invalid_response",
            "seashore_response",
            "seashore login returned no session token" + (f": {_scrub(raw, cdk=cfg.cdk)[:200]}" if raw.strip() else ""),
            retryable=True,
            operation="seashore_login",
            status_code=status_code,
        )
    return {
        "ok": True,
        "status": "completed",
        "operation": "seashore_login",
        "source": "seashore",
        "status_code": status_code,
        "token": token,
        "quota": _quota_from(parsed),
    }


def query_seashore_quota(
    *,
    runtime_config: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    config: SeashoreConfig | None = None,
    transport: Callable[..., tuple[int, Any]] | None = None,
) -> dict[str, Any]:
    """Sign in and read the account snapshot (``GET /api/publisher/me``)."""
    cfg = config if config is not None else resolve_seashore_config(runtime_config, options=options)
    login = seashore_login(config=cfg, transport=transport)
    if not login.get("ok"):
        return login
    token = str(login["token"])
    outcome = _call("GET", cfg.url("/api/publisher/me"), config=cfg, token=token, transport=transport)
    if isinstance(outcome, dict):
        return outcome
    status_code, body = outcome
    if status_code >= 400:
        return _classify_http_failure(status_code, body, config=cfg, token=token, operation="seashore_quota")
    parsed, _ = _parse_body(body)
    quota = _quota_from({**_quota_from(login.get("quota", {})), **parsed})
    return {
        "ok": True,
        "status": "completed",
        "operation": "seashore_quota",
        "source": "seashore",
        "status_code": status_code,
        "quota": quota,
    }


def submit_seashore_team_tasks(
    tokens: Any,
    *,
    runtime_config: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    config: SeashoreConfig | None = None,
    transport: Callable[..., tuple[int, Any]] | None = None,
) -> dict[str, Any]:
    """Submit AT(s) to the TEAM auto-open pipeline (``POST /api/publisher/team/tasks``)."""
    cfg = config if config is not None else resolve_seashore_config(runtime_config, options=options)
    items = _normalize_tokens(tokens)
    if not items:
        return _failure(
            "seashore_missing_tokens",
            "seashore_validation",
            "seashore TEAM submit requires at least one Access Token",
            retryable=False,
            operation="seashore_team_submit",
        )
    login = seashore_login(config=cfg, transport=transport)
    if not login.get("ok"):
        return login
    session_token = str(login["token"])
    payload: dict[str, Any] = {"access_token": items[0]} if len(items) == 1 else {"access_tokens": items}
    outcome = _call(
        "POST",
        cfg.url("/api/publisher/team/tasks"),
        config=cfg,
        payload=payload,
        token=session_token,
        transport=transport,
    )
    if isinstance(outcome, dict):
        return outcome
    status_code, body = outcome
    if status_code >= 400:
        return _classify_http_failure(
            status_code, body, config=cfg, token=session_token, operation="seashore_team_submit"
        )
    parsed, _ = _parse_body(body)
    if not parsed:
        return _failure(
            "seashore_invalid_response",
            "seashore_response",
            "seashore TEAM submit returned an empty or non-JSON response",
            retryable=True,
            operation="seashore_team_submit",
            status_code=status_code,
        )
    single = parsed.get("task") if isinstance(parsed.get("task"), Mapping) else None
    tasks = [dict(single)] if single else [dict(t) for t in (parsed.get("tasks") or []) if isinstance(t, Mapping)]
    count = safe_int(parsed.get("count"), len(tasks))
    if count <= 0 and not tasks:
        return _failure(
            "seashore_rejected",
            "seashore_response",
            _scrub(str(parsed.get("error") or "seashore rejected the TEAM submission"), cdk=cfg.cdk),
            retryable=False,
            operation="seashore_team_submit",
            status_code=status_code,
        )
    return {
        "ok": True,
        "status": "submitted",
        "operation": "seashore_team_submit",
        "source": "seashore",
        "status_code": status_code,
        "accepted": count or len(tasks),
        "skipped_capacity": safe_int(parsed.get("skipped_capacity"), 0),
        "available_slots": safe_int(parsed.get("available_slots"), 0),
        "tasks": tasks,
    }


def list_seashore_team_tasks(
    *,
    runtime_config: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    config: SeashoreConfig | None = None,
    transport: Callable[..., tuple[int, Any]] | None = None,
) -> dict[str, Any]:
    """Read the TEAM task list, failure summary and card pool (``GET /api/publisher/team/tasks``)."""
    cfg = config if config is not None else resolve_seashore_config(runtime_config, options=options)
    login = seashore_login(config=cfg, transport=transport)
    if not login.get("ok"):
        return login
    session_token = str(login["token"])
    outcome = _call(
        "GET",
        cfg.url("/api/publisher/team/tasks"),
        config=cfg,
        token=session_token,
        transport=transport,
    )
    if isinstance(outcome, dict):
        return outcome
    status_code, body = outcome
    if status_code >= 400:
        return _classify_http_failure(
            status_code, body, config=cfg, token=session_token, operation="seashore_team_tasks"
        )
    parsed, _ = _parse_body(body)
    tasks = parsed.get("tasks") if isinstance(parsed.get("tasks"), list) else []
    return {
        "ok": True,
        "status": "completed",
        "operation": "seashore_team_tasks",
        "source": "seashore",
        "status_code": status_code,
        "tasks": tasks,
        "failure_summary": parsed.get("failure_summary") if isinstance(parsed.get("failure_summary"), list) else [],
        "card_pool": parsed.get("card_pool") if isinstance(parsed.get("card_pool"), Mapping) else {},
        "summary": parsed.get("summary") if isinstance(parsed.get("summary"), Mapping) else {},
    }


def _normalize_tokens(tokens: Any) -> list[str]:
    if isinstance(tokens, str):
        items = tokens.replace(",", "\n").splitlines()
    elif isinstance(tokens, (list, tuple, set)):
        items = [str(item or "") for item in tokens]
    else:
        items = []
    return [item.strip() for item in items if item.strip()]


def submit_seashore_onestop(
    tokens: Any,
    *,
    runtime_config: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    config: SeashoreConfig | None = None,
    transport: Callable[..., tuple[int, Any]] | None = None,
) -> dict[str, Any]:
    """Submit Access Token(s) for one-stop chaining (``/publisher/onestop/submit``)."""
    cfg = config if config is not None else resolve_seashore_config(runtime_config, options=options)
    items = _normalize_tokens(tokens)
    if not items:
        return _failure(
            "seashore_missing_tokens",
            "seashore_validation",
            "seashore one-stop requires at least one Access Token",
            retryable=False,
            operation="seashore_onestop_submit",
        )
    login = seashore_login(config=cfg, transport=transport)
    if not login.get("ok"):
        return login
    session_token = str(login["token"])
    outcome = _call(
        "POST",
        cfg.url("/api/publisher/onestop/submit"),
        config=cfg,
        payload={"tokens": items},
        token=session_token,
        transport=transport,
    )
    if isinstance(outcome, dict):
        return outcome
    status_code, body = outcome
    if status_code >= 400:
        return _classify_http_failure(
            status_code, body, config=cfg, token=session_token, operation="seashore_onestop_submit"
        )
    parsed, raw = _parse_body(body)
    if not parsed:
        return _failure(
            "seashore_invalid_response",
            "seashore_response",
            "seashore one-stop submit returned an empty or non-JSON response",
            retryable=True,
            operation="seashore_onestop_submit",
            status_code=status_code,
        )
    accepted = safe_int(parsed.get("accepted"), 0)
    rejected: list[dict[str, Any]] = []
    for item in parsed.get("items") or []:
        if not isinstance(item, Mapping) or item.get("accepted"):
            continue
        rejected.append(
            {
                "index": safe_int(item.get("index"), 0),
                "reason_code": str(item.get("reason_code") or "").strip(),
                "reason": _scrub(str(item.get("reason") or ""), cdk=cfg.cdk, token=session_token),
            }
        )
    if accepted <= 0:
        reason = rejected[0]["reason"] if rejected else str(parsed.get("error") or "seashore rejected every token")
        code = rejected[0]["reason_code"] if rejected and rejected[0]["reason_code"] else ""
        error = _failure(
            "seashore_rejected",
            "seashore_response",
            _scrub(reason, cdk=cfg.cdk, token=session_token),
            retryable=False,
            operation="seashore_onestop_submit",
            status_code=status_code,
            server_code=code,
        )
        error["rejected"] = rejected
        return error
    return {
        "ok": True,
        "status": "submitted",
        "operation": "seashore_onestop_submit",
        "source": "seashore",
        "status_code": status_code,
        "accepted": accepted,
        "rejected": rejected,
        "items": parsed.get("items") or [],
        "quota": login.get("quota", {}),
    }


def list_seashore_onestop_tasks(
    *,
    runtime_config: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    config: SeashoreConfig | None = None,
    transport: Callable[..., tuple[int, Any]] | None = None,
) -> dict[str, Any]:
    """Read the publisher's one-stop tasks (``GET /api/publisher/onestop/tasks``)."""
    cfg = config if config is not None else resolve_seashore_config(runtime_config, options=options)
    login = seashore_login(config=cfg, transport=transport)
    if not login.get("ok"):
        return login
    session_token = str(login["token"])
    outcome = _call(
        "GET",
        cfg.url("/api/publisher/onestop/tasks"),
        config=cfg,
        token=session_token,
        transport=transport,
    )
    if isinstance(outcome, dict):
        return outcome
    status_code, body = outcome
    if status_code >= 400:
        return _classify_http_failure(
            status_code, body, config=cfg, token=session_token, operation="seashore_onestop_tasks"
        )
    parsed, _ = _parse_body(body)
    tasks = parsed.get("tasks") if isinstance(parsed.get("tasks"), list) else []
    return {
        "ok": True,
        "status": "completed",
        "operation": "seashore_onestop_tasks",
        "source": "seashore",
        "status_code": status_code,
        "tasks": tasks,
    }


def _task_link(task: Mapping[str, Any]) -> str:
    return str(task.get("pay_link") or task.get("paylink") or task.get("pay_link_url") or "").strip()


def _summarize_tasks(tasks: list[Any], *, skip_ids: set[str]) -> list[dict[str, Any]]:
    summary: list[dict[str, Any]] = []
    for task in tasks:
        if not isinstance(task, Mapping):
            continue
        task_id = str(task.get("id") or "")
        if task_id and task_id in skip_ids:
            continue
        summary.append(
            {
                "id": task_id,
                "status": str(task.get("status") or "").strip(),
                "email": str(task.get("email") or "").strip(),
                "token_masked": str(task.get("token_masked") or "").strip(),
                "chain_ok": bool(task.get("chain_ok")),
                "failed_reason": str(task.get("failed_reason") or "").strip(),
                "pay_link": _task_link(task),
            }
        )
    return summary


def extract_link_via_seashore(
    access_token: str,
    *,
    payment_method: str = "upi",
    runtime_config: Mapping[str, Any] | None = None,
    options: Mapping[str, Any] | None = None,
    config: SeashoreConfig | None = None,
    transport: Callable[..., tuple[int, Any]] | None = None,
    wait_seconds: int | None = None,
    poll_interval: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Submit one AT to Seashore one-stop and (optionally) wait for its pay link.

    ``wait_seconds=0`` returns right after the submit; with a positive budget it
    polls ``/publisher/onestop/tasks`` until the new task reaches a terminal
    status, exposes a ``pay_link``, or the budget runs out. ``None`` uses
    ``SeashoreConfig.wait_seconds`` / ``poll_interval_seconds``.
    """
    method = str(payment_method or "upi").strip().lower()
    token = str(access_token or "").strip()
    if not token:
        return _failure(
            "missing_access_token",
            "seashore_validation",
            "seashore one-stop requires a non-empty access_token",
            retryable=False,
            operation="extract_link",
        )
    cfg = config if config is not None else resolve_seashore_config(runtime_config, options=options)
    budget = cfg.wait_seconds if wait_seconds is None else max(0, safe_int(wait_seconds, 0))
    interval = (
        cfg.poll_interval_seconds if poll_interval is None else _safe_float(poll_interval, cfg.poll_interval_seconds)
    )

    baseline_ids: set[str] = set()
    if budget > 0:
        before = list_seashore_onestop_tasks(config=cfg, transport=transport)
        if before.get("ok"):
            baseline_ids = {str(t.get("id") or "") for t in before.get("tasks", []) if isinstance(t, Mapping)}

    submit = submit_seashore_onestop(token, config=cfg, transport=transport)
    if not submit.get("ok"):
        submit.setdefault("payment_method", method)
        return submit
    if budget <= 0:
        return {
            "ok": True,
            "status": "submitted",
            "operation": "extract_link",
            "payment_method": method,
            "source": "seashore",
            "link_type": "seashore_onestop",
            "accepted": submit.get("accepted", 0),
        }

    deadline = clock() + budget
    last_error: dict[str, Any] | None = None
    while True:
        listing = list_seashore_onestop_tasks(config=cfg, transport=transport)
        if listing.get("ok"):
            last_error = None
            tasks = _summarize_tasks(listing.get("tasks") or [], skip_ids=baseline_ids)
            for task in tasks:
                link = task["pay_link"]
                if task["status"] == "pay_ok" or (link and task["chain_ok"]):
                    return {
                        "ok": True,
                        "status": "completed" if task["status"] == "pay_ok" else "link_ready",
                        "operation": "extract_link",
                        "payment_method": method,
                        "source": "seashore",
                        "link_type": "seashore_onestop",
                        "url": link,
                        "seashore_task_id": task["id"],
                        "seashore_status": task["status"],
                    }
                if task["status"] in TERMINAL_TASK_STATUSES:
                    return _failure(
                        f"seashore_{task['status']}",
                        "seashore_task",
                        task["failed_reason"] or f"seashore task ended as {task['status']}",
                        retryable=False,
                        operation="extract_link",
                        server_code=task["status"],
                    )
            # No new task yet (or still chaining): keep polling.
        else:
            last_error = listing
        if clock() >= deadline:
            break
        sleep(interval)
    if last_error is not None:
        last_error.setdefault("payment_method", method)
        return last_error
    return {
        "ok": False,
        "status": "timed_out",
        "operation": "extract_link",
        "payment_method": method,
        "source": "seashore",
        "error": f"seashore one-stop task did not produce a pay link within {budget}s",
        "error_code": "seashore_timeout",
        "error_stage": "seashore_task",
        "retryable": True,
    }


__all__ = [
    "DEFAULT_SEASHORE_API_BASE",
    "DEFAULT_SEASHORE_TIMEOUT_SECONDS",
    "TEAM_CDK_PREFIX",
    "TERMINAL_TASK_STATUSES",
    "SeashoreConfig",
    "extract_link_via_seashore",
    "list_seashore_onestop_tasks",
    "list_seashore_team_tasks",
    "query_seashore_quota",
    "resolve_seashore_config",
    "seashore_cdk_kind",
    "seashore_login",
    "submit_seashore_onestop",
    "submit_seashore_team_tasks",
]
