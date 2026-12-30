"""Batch orchestration for the 优惠 (promotion) check.

Split out of :mod:`sms_tool.accounts.account_promotion` so that module owns only
the probe: ``check_account_promotion`` and its parse/label/code helpers. This
module owns everything about running that probe across many saved accounts --
proxy rotation, 429 throttling, result persistence, progress events, and the
two whole-batch guards that stop a dead
egress pool from consuming the account list: a one-shot preflight and a
consecutive-failure circuit breaker.

The split is what keeps the probe module off the desktop read path's import
cost: ``desktop_read`` reads ``promotion_states`` and ``account_promotion``;
only the batch entry points (CLI / account-health queue) import this module, so
the provider handshake and the payment catalog stay out of a read-only desktop
start.

Callers import :func:`refresh_promotion_statuses` from here.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from .account_identity import account_identity
from .account_liveness import browser_fetch_for_account
from .account_promotion import (
    check_account_promotion,
    has_fresh_complete_prefetched_promotion,
    promotion_status_code,
)
from .recovery_state import is_transient_transport_error
from ..kernel.circuit_breaker import BatchCircuitBreaker
from ..config import CFG
from ..kernel.promotion_states import PROMOTION_STATE_PROBE_FAILED

from ..proxy.edge_probe import DEAD, probe_openai_edge
from ..proxy.routing import operation_proxy_candidates, parse_lane_proxy_pool

logger = logging.getLogger(__name__)

# Rate-limit response: worth one delayed retry. Bounds exist so a hostile or
# fat-fingered ``Retry-After`` cannot park a batch run.
PROMOTION_THROTTLE_STATUS = 429
PROMOTION_THROTTLE_DEFAULT_BACKOFF = 1.5
PROMOTION_THROTTLE_MAX_BACKOFF = 5.0

# Batch preflight. On 2026-09-29 a wholly dead pool (every candidate a transport
# timeout) turned a 15-account run into ~95 silent minutes: each account walked
# all ~19 candidates at 20s each and emitted nothing until it finished. Probing
# a few candidates first fails the batch in seconds instead.
# 2026-12-16: 6s / 3 samples aborted a healthy Oxylabs JP pool -- its sessions
# answer in 4.2-5.6s with occasional >6s tail timeouts, and only the first three
# were sampled. The timeout now fits that latency, five samples are probed
# concurrently so a dead pool still aborts in one timeout window.
PROMOTION_PREFLIGHT_SAMPLE = 5
PROMOTION_PREFLIGHT_TIMEOUT_SECONDS = 12.0


def _load_promotion_accounts(
    emails: list[str] | None,
    get_account_record: Any,
    list_paypal_accounts: Any,
) -> list[dict[str, Any]]:
    requested = [str(e or "").strip().lower() for e in (emails or []) if str(e or "").strip()]
    if not requested:
        requested = [str(row.get("email") or "").strip().lower() for row in list_paypal_accounts()]
    requested = list(dict.fromkeys(e for e in requested if e))
    accounts: list[dict[str, Any]] = []
    for email in requested:
        record = get_account_record(email)
        data: dict[str, Any] = {"email": email}
        if record:
            try:
                data.update(json.loads(record.get("raw_json") or "{}"))
            except (ValueError, TypeError):
                pass
            data.setdefault("access_token", record.get("access_token") or "")
            if not str(data.get("device_id") or "").strip():
                data["device_id"] = record.get("device_id") or ""
            if not str(data.get("cookie_header") or "").strip():
                data["cookie_header"] = record.get("cookie_header") or ""
        accounts.append(data)
    return accounts


def _should_skip_promotion_preflight(
    skip_preflight: bool,
    accounts: list[dict[str, Any]],
    on_preflight_done: Callable[[], None] | None,
) -> bool:
    if skip_preflight:
        return True
    if accounts and all(has_fresh_complete_prefetched_promotion(item) for item in accounts):
        if on_preflight_done is not None:
            on_preflight_done()
        return True
    return False


def _run_promotion_preflight(
    proxy: str | None,
    proxy_pool: str | list[str] | None,
    *,
    total: int,
    emit_fn: Callable[..., None],
    on_preflight_done: Callable[[], None] | None,
) -> dict[str, Any] | None:
    preflight = _preflight_egress(
        _promotion_egress_candidates(proxy, proxy_pool),
        timeout=PROMOTION_PREFLIGHT_TIMEOUT_SECONDS,
        sample=PROMOTION_PREFLIGHT_SAMPLE,
    )
    if not preflight["ok"]:
        emit_fn(
            "batch_aborted",
            "failed",
            total=total,
            detail=f"出口池预检失败：{preflight['checked']} 个候选均无响应，已中止以免整批空转",
        )
        return _preflight_failure_result(total, preflight)
    if on_preflight_done is not None:
        on_preflight_done()
    return None


def _probe_promotion_account(
    account: dict[str, Any],
    *,
    proxy: str | None,
    timeout: int,
    proxy_pool: str | list[str] | None,
    browser_fetch: Any,
    emit_if_enabled: Callable[..., None],
    total: int,
    email: str,
) -> tuple[dict[str, Any], str | None]:
    """Run the proxy-candidate promotion probe for one account."""
    used_proxy = proxy
    candidates = _promotion_proxy_candidates(account, proxy, proxy_pool)
    # Bound total serial probing per account so a slow/dead proxy pool cannot
    # silently stall batch promotion for minutes (observed 4m07s for 1 account).
    total_budget = max(25.0, min(55.0, float(timeout or 20) * 2.5))
    deadline = time.monotonic() + total_budget
    probe: dict[str, Any] | None = None
    for index, candidate in enumerate(candidates):
        remaining = deadline - time.monotonic()
        if index > 0 and remaining <= 0:
            break
        probe_timeout = max(5, min(int(timeout or 20), int(remaining)))
        emit_if_enabled(
            "proxy_attempt",
            "running",
            account_ref=email,
            total=total,
            detail=f"代理 {index + 1}/{len(candidates)}",
        )
        probe = check_account_promotion(
            account,
            proxy=candidate,
            timeout=probe_timeout,
            browser_fetch=browser_fetch,
            coupon_probe=True,
            team_coupon_probe=True,
        )
        used_proxy = candidate
        if probe.get("ok"):
            break
        backoff = _promotion_throttle_backoff(probe)
        if backoff is not None:
            time.sleep(min(backoff, max(0.0, deadline - time.monotonic())))
            if index >= len(candidates) - 1:
                probe = check_account_promotion(
                    account,
                    proxy=candidate,
                    timeout=probe_timeout,
                    browser_fetch=browser_fetch,
                    coupon_probe=True,
                    team_coupon_probe=True,
                )
                break
            continue
        if not _retryable_promotion_transport(probe) or index >= len(candidates) - 1:
            break
    probe = probe or {
        "ok": False,
        "promotion_status": "检测失败",
        "error": "no_promotion_proxy_available",
    }
    return probe, used_proxy


def _run_promotion_account(
    account: dict[str, Any],
    *,
    proxy: str | None,
    timeout: int,
    proxy_pool: str | list[str] | None,
    breaker: Any,
    emit_if_enabled: Callable[..., None],
    total: int,
    mark_promotion_status: Callable[..., Any],
) -> dict[str, Any]:
    email = str(account.get("email") or "").strip().lower()
    if breaker.tripped:
        emit_if_enabled(
            "account_completed",
            "skipped",
            account_ref=email,
            total=total,
            detail="批次已熔断，跳过",
        )
        return {
            "email": email,
            "ok": False,
            "promotion_status": "批次已熔断",
            "promotion_state": PROMOTION_STATE_PROBE_FAILED,
            "persisted": False,
            "skipped": True,
            "probe": {"ok": False, "error": "batch_circuit_open"},
        }
    try:
        with browser_fetch_for_account(account, proxy=proxy, timeout=timeout) as browser_fetch:
            browser_identity = account_identity(account).get("browser_identity") or {}
            # Prefer saved browser context; fall back to protocol transport cleanly.
            browser_fallback = ("browser" if browser_fetch is not None else "unavailable") if browser_identity else ""
            probe, _used_proxy = _probe_promotion_account(
                account,
                proxy=proxy,
                timeout=timeout,
                proxy_pool=proxy_pool,
                browser_fetch=browser_fetch,
                emit_if_enabled=emit_if_enabled,
                total=total,
                email=email,
            )
            if browser_fallback == "unavailable":
                probe.setdefault("browser_fallback", "unavailable")
        label = str(probe.get("promotion_status") or "")
        if not str(probe.get("promotion_state") or "").strip():
            probe["promotion_state"] = promotion_status_code(probe)
        persisted = mark_promotion_status(email, label, promotion_result=probe) if email else False
        result = {
            "email": email,
            "ok": bool(probe.get("ok")),
            "promotion_status": label,
            "promotion_state": str(probe.get("promotion_state") or ""),
            "team_trial_eligible": bool(probe.get("team_trial_eligible")),
            "team_trial_state": str(probe.get("team_trial_state") or ""),
            "persisted": bool(persisted),
            "probe": probe,
            "promotion_display": label,
        }
    except Exception as exc:
        result = {
            "email": email,
            "ok": False,
            "promotion_status": "检测失败",
            "promotion_state": PROMOTION_STATE_PROBE_FAILED,
            "persisted": False,
            "probe": {"ok": False, "error": str(exc)[:200]},
        }
    if result.get("ok") and result.get("persisted"):
        breaker.record_success()
    else:
        breaker.record(_promotion_env_failure_class(result))
    emit_if_enabled(
        "account_completed",
        "completed" if result.get("ok") and result.get("persisted") else "failed",
        account_ref=email,
        total=total,
        detail=str(result.get("promotion_status") or "检测完成"),
    )
    return result


def _run_promotion_workers(
    accounts: list[dict[str, Any]], run: Callable[[dict[str, Any]], dict[str, Any]], max_workers: int
):
    if max_workers <= 1 or len(accounts) <= 1:
        return [run(account) for account in accounts]
    results: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = [executor.submit(run, account) for account in accounts]
        for future in as_completed(futures):
            results.append(future.result())
    return results


def _promotion_batch_counts(results: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "success": sum(1 for item in results if item.get("ok")),
        "unauthorized": sum(1 for item in results if _promotion_status_code(item) == 401),
        "transport_failed": sum(1 for item in results if _promotion_failure_class(item) == "transport"),
        "persist_failed": sum(1 for item in results if not item.get("persisted") and not item.get("skipped")),
        "trial_eligible": sum(
            1
            for item in results
            if isinstance(item.get("probe"), dict)
            and (bool(item["probe"].get("plus_trial_eligible")) or bool(item["probe"].get("team_trial_eligible")))
        ),
        "team_trial_eligible": sum(
            1
            for item in results
            if isinstance(item.get("probe"), dict) and bool(item["probe"].get("team_trial_eligible"))
        ),
    }


def refresh_promotion_statuses(
    emails: list[str] | None = None,
    workers: int = 4,
    proxy: str | None = None,
    timeout: int = 20,
    proxy_pool: str | list[str] | None = None,
    *,
    emit_batch_events: bool = True,
    skip_preflight: bool = False,
    on_preflight_done: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Probe plan/promotion for saved accounts and persist ``promotion_status``."""
    from ..storage import get_account_record, list_paypal_accounts, mark_promotion_status

    accounts = _load_promotion_accounts(emails, get_account_record, list_paypal_accounts)

    try:
        requested_workers = int(workers or 1)
    except (TypeError, ValueError):
        requested_workers = 1
    max_workers = max(1, min(requested_workers, 16, len(accounts) or 1))
    run_id = uuid.uuid4().hex

    def _emit_if_enabled(
        stage: str,
        status: str,
        *,
        account_ref: str = "",
        total: int = 0,
        detail: str = "",
    ) -> None:
        if emit_batch_events:
            _emit_account_batch_event(run_id, stage, status, account_ref=account_ref, total=total, detail=detail)

    _emit_if_enabled("batch_started", "running", total=len(accounts), detail="账号优惠检测开始")

    breaker = _promotion_batch_breaker()
    if not _should_skip_promotion_preflight(skip_preflight, accounts, on_preflight_done):
        aborted = _run_promotion_preflight(
            proxy,
            proxy_pool,
            total=len(accounts),
            emit_fn=_emit_if_enabled,
            on_preflight_done=on_preflight_done,
        )
        if aborted is not None:
            return aborted

    def run(account: dict[str, Any]) -> dict[str, Any]:
        return _run_promotion_account(
            account,
            proxy=proxy,
            timeout=timeout,
            proxy_pool=proxy_pool,
            breaker=breaker,
            emit_if_enabled=_emit_if_enabled,
            total=len(accounts),
            mark_promotion_status=mark_promotion_status,
        )

    results = _run_promotion_workers(accounts, run, max_workers)
    counts = _promotion_batch_counts(results)
    success = counts["success"]
    unauthorized = counts["unauthorized"]
    transport_failed = counts["transport_failed"]
    persist_failed = counts["persist_failed"]
    trial_eligible = counts["trial_eligible"]
    team_trial_eligible = counts["team_trial_eligible"]
    _emit_if_enabled(
        "batch_completed",
        "completed" if success == len(results) and not persist_failed and not breaker.tripped else "failed",
        total=len(results),
        detail=(
            f"完成 {len(results)} 个账号，成功 {success}，401 {unauthorized}，"
            f"传输失败 {transport_failed}，保存失败 {persist_failed}"
            + (f"，Team 5席试用 {team_trial_eligible}" if team_trial_eligible else "")
            + (f"；连续环境失败触发熔断（{breaker.tripped_class}），剩余账号已跳过" if breaker.tripped else "")
        ),
    )
    return {
        "ok": bool(results) and success == len(results) and not persist_failed and not breaker.tripped,
        "circuit_breaker_tripped": breaker.tripped,
        "total": len(results),
        "success": success,
        "failed": len(results) - success,
        "unauthorized": unauthorized,
        "transport_failed": transport_failed,
        "persist_failed": persist_failed,
        "trial_eligible": trial_eligible,
        "team_trial_eligible": team_trial_eligible,
        "results": results,
    }


def _promotion_proxy_candidates(
    account: dict[str, Any], proxy: str | None, proxy_pool: str | list[str] | None
) -> list[str | None]:
    """Return candidates from the canonical operation-proxy decision point.

    The desktop forwards the pool's first entry as ``--proxy`` alongside the full
    ``--proxy-pool`` (``BackendCommandPlanner.AppendProxyPool``). Treating that
    duplicate as a dedicated explicit egress pinned every account in a batch to
    one sticky session (measured 2026-12-16: 48/48 ``代理 1/10``) and defeated
    the pool's own per-account rotation, so an explicit value already covered by
    the pool is dropped to it. A genuinely separate explicit proxy keeps
    precedence, as does an enabled registration affinity.
    """
    pool = parse_lane_proxy_pool(proxy_pool)
    explicit = parse_lane_proxy_pool(proxy)
    if pool and explicit and all(item in pool for item in explicit):
        explicit = []
    candidates = operation_proxy_candidates(
        account,
        operation="promotion",
        explicit=explicit or None,
        pool=pool or None,
        config=CFG,
    )
    return [item.proxy for item in candidates] or [None]


def _retryable_promotion_transport(probe: dict[str, Any] | None) -> bool:
    if not isinstance(probe, dict) or probe.get("ok"):
        return False
    if probe.get("status_code"):
        return False
    error = str(probe.get("error") or "").lower()
    if not error or error == "no_promotion_proxy_available":
        return False
    return is_transient_transport_error(error) or "curl: (5)" in error


def _promotion_throttle_backoff(probe: dict[str, Any] | None) -> float | None:
    """Seconds to wait before retrying a throttled probe, else ``None``.

    Only HTTP 429 is throttled. **401 is deliberately not retryable** -- the
    access token is dead, so a second attempt just burns a proxy slot and adds
    latency (``test_promotion_401_stays_in_promotion_namespace`` locks that in).
    When the endpoint sends ``Retry-After`` we honour it, clamped so a hostile
    or misconfigured value cannot stall a batch run.
    """
    if not isinstance(probe, dict) or probe.get("ok"):
        return None
    try:
        code = int(probe.get("status_code") or 0)
    except (TypeError, ValueError):
        return None
    if code != PROMOTION_THROTTLE_STATUS:
        return None
    try:
        seconds = float(str(probe.get("retry_after") or "").strip())
    except (TypeError, ValueError):
        return PROMOTION_THROTTLE_DEFAULT_BACKOFF
    if seconds < 0:
        return PROMOTION_THROTTLE_DEFAULT_BACKOFF
    return min(seconds, PROMOTION_THROTTLE_MAX_BACKOFF)


def _promotion_status_code(item: dict[str, Any]) -> int:
    try:
        return int((item.get("probe") or {}).get("status_code") or 0)
    except (TypeError, ValueError, AttributeError):
        return 0


def _promotion_failure_class(item: dict[str, Any]) -> str:
    if item.get("ok"):
        return "ok"
    code = _promotion_status_code(item)
    if code == 401:
        return "unauthorized"
    _raw_probe: object = item.get("probe")
    probe: dict = _raw_probe if isinstance(_raw_probe, dict) else {}
    if not code and _retryable_promotion_transport(probe):
        return "transport"
    return "probe"


def _promotion_batch_breaker() -> BatchCircuitBreaker:
    """Whole-batch breaker, sharing the registration batch-policy keys."""
    registration_cfg = CFG.get("registration")
    if not isinstance(registration_cfg, dict):
        registration_cfg = {}
    raw_threshold = registration_cfg.get("batch_circuit_breaker_threshold")
    try:
        threshold = max(1, int(raw_threshold or 3))
    except (TypeError, ValueError):
        threshold = 3
    enabled = registration_cfg.get("batch_circuit_breaker_enabled", True) not in (
        False,
        0,
        "0",
        "false",
        "False",
        "no",
    )
    return BatchCircuitBreaker(threshold, enabled=enabled)


def _promotion_env_failure_class(result: dict[str, Any]) -> str:
    """Map one account outcome onto the shared batch-breaker vocabulary.

    Only ``transport`` (no HTTP reply through *any* candidate) is an environment
    failure. ``unauthorized`` / ``probe`` prove an HTTP reply came back, so the
    environment is alive and the consecutive count must reset.
    """
    return "network" if _promotion_failure_class(result) == "transport" else "account"


def _promotion_egress_candidates(proxy: str | None, proxy_pool: str | list[str] | None) -> list[str]:
    """Distinct explicit + pool candidates the preflight should sample."""
    values = [str(proxy or "").strip()]
    values.extend(str(item or "").strip() for item in parse_lane_proxy_pool(proxy_pool))
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _preflight_sample(candidates: list[str], sample: int) -> list[str]:
    """Up to ``sample`` candidates spread evenly across the whole pool.

    The first ``sample`` entries (the old behaviour) probed the same leading rows
    every run: with a 10-entry pool and sample 5 the back half was never checked,
    so a healthy tail could not save a dead-prefix pool. Spacing includes both
    ends and stays deterministic (no randomness) so logs and tests repeat.
    """
    count = max(1, sample)
    total = len(candidates)
    if total <= count:
        return list(candidates)
    if count == 1:
        return [candidates[total // 2]]
    step = (total - 1) / (count - 1)
    return [candidates[round(index * step)] for index in range(count)]


def _preflight_egress(candidates: list[str], *, timeout: float, sample: int) -> dict[str, Any]:
    """Probe up to ``sample`` candidates concurrently; ``ok`` when any answers.

    ``DEAD`` is a transport failure (no HTTP reply); ``CLEAN`` / ``BLOCKED`` /
    ``DEGRADED`` all prove the proxy carried the request to the edge, so the pool
    is usable. Direct egress (no candidates) is always ok. The samples run in one
    timeout window instead of ``sample x timeout``, so widening the sample does
    not lengthen the abort path for a dead pool.
    """
    if not candidates:
        return {"ok": True, "checked": 0, "alive": 0, "detail": "direct"}
    probes = _preflight_sample(candidates, sample)
    with ThreadPoolExecutor(max_workers=len(probes)) as executor:
        verdicts = list(executor.map(lambda candidate: probe_openai_edge(candidate, timeout=timeout), probes))
    alive = sum(1 for verdict in verdicts if verdict.status != DEAD)
    return {
        "ok": alive > 0,
        "checked": len(probes),
        "alive": alive,
        "detail": "pool" if alive else "all_dead",
    }


def _preflight_failure_result(requested: int, preflight: dict[str, Any]) -> dict[str, Any]:
    """Result shape for a batch aborted before any account was probed."""
    return {
        "ok": False,
        "total": 0,
        "requested": requested,
        "success": 0,
        "failed": 0,
        "unauthorized": 0,
        "transport_failed": requested,
        "persist_failed": 0,
        "trial_eligible": 0,
        "team_trial_eligible": 0,
        "results": [],
        "error": "出口池预检失败：候选代理全部无响应，已中止以免整批空转",
        "error_code": "egress_pool_unavailable",
        "preflight": preflight,
        "circuit_breaker_tripped": False,
    }


def _emit_account_batch_event(
    run_id: str,
    stage: str,
    status: str,
    *,
    account_ref: str = "",
    total: int = 0,
    detail: str = "",
) -> None:
    try:
        from ..desktop.ipc import emit_event

        emit_event(
            {
                "domain": "account_promotion",
                "run_id": run_id,
                "account_ref": account_ref,
                "stage": stage,
                "status": status,
                "total": int(total or 0),
                "detail": detail,
            }
        )
    except Exception:
        pass


__all__ = ["refresh_promotion_statuses"]
