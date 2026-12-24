"""CLI boundary for registration pipeline commands.

The registration domain modules (``sms_tool.registration.orchestrator``, ``batch_runner``,
``storage``) own protocol behavior and persistence.  This module only
orchestrates ``argparse`` values into those domain calls.
``RegistrationCommandContext`` keeps the legacy CLI's replaceable hooks
explicit so tests can continue patching ``sms_tool.cli`` symbols.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from ..registration.batch_runner import ensure_batch_sentinel_readiness
from ..config import is_remote_browser_driver, validate_registration_driver_config
from ..proxy.entry import parse_proxy
from ..registration.preflight import CLOUDFLARE_CHALLENGE_MARKER
from ..kernel.sanitizer import sanitize_log_text
from .helpers import safe_print

logger = logging.getLogger(__name__)

# Free-text markers the WPF host matches against this process's stdout.
# They are a contract in the weakest possible form -- a bare substring, no
# version, no schema -- and the host silently stops reacting if one changes.
# Keep each value byte-identical to `BackendTextMarkers` in
# SmsWorkbench.Contracts; tests/workbench/test_backend_text_markers.py asserts that.

from .registration_contract import SAVED_SESSION_MARKER, RegistrationCommandContext, logger  # noqa: F401

# Re-exports from the split stage modules (2026-12-20 deep scan D3): the CLI
# and the tests patch/import these names on this module.
from .registration_promotion import (  # noqa: F401
    _PROMOTION_SUM_KEYS,
    AsyncPromotionQueue,
    _dispatch_post_save_promotion,
    _promotion_callable_kwargs,
    _promotion_queue_workers,
    check_registered_promotions,
    merge_promotion_reports,
    probe_promotion_now,
)
from .registration_persist import (  # noqa: F401
    _PERSISTENCE_KEY,
    _account_pipeline_timing,
    _audit_pending_on_persist_failure,
    _audit_registration_once,
    _hydrate_result_metadata,
    _persist_registration_result_core,
    _result_at_probe_ok,
    _write_session_file_atomic,
    build_registration_batch_summary,
    persist_registration_result,
    registration_pipeline_timing,
    save_registration_results,
)
from .registration_at200 import (  # noqa: F401
    _run_at200_round_batch,
    registration_phone_pool,
    run_target_at200,
)


def _preflight_host_label(candidate: Any) -> str:
    """Credential-free ``host:port`` for progress lines and per-host accounting."""
    entry = parse_proxy(candidate)
    if entry is None:
        return str(candidate or "").strip() or "-"
    return f"{entry.host}:{entry.port}"


def _preflight_limits(config: Mapping[str, Any] | None) -> tuple[int | str, float]:
    """``(per-host failure cap or ``"auto"``, wall-clock budget seconds)``.

    ``"auto"`` derives each host's cap from the number of candidates that host
    actually has in the pool being probed, so no pool-size number is hardcoded.

    Defaults come from the 2026-09-13 outage: a 30-candidate, three-provider pool
    where every route was dead burned 10m51s of a silent black screen before
    ``exit 2``. Both guards only ever *shorten* an all-fail run -- a single
    healthy candidate still returns immediately, so they cannot hide a working
    route that the unbounded loop would have found.
    """
    section = (config or {}).get("registration") or {}
    if not isinstance(section, Mapping):
        section = {}

    def _int(name: str, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(section.get(name, default))))
        except (TypeError, ValueError):
            return default

    def _float(name: str, default: float, low: float, high: float) -> float:
        try:
            return max(low, min(high, float(section.get(name, default))))
        except (TypeError, ValueError):
            return default

    raw_cap = section.get("preflight_max_consecutive_failures_per_host")
    cap: int | str = (
        "auto"
        if isinstance(raw_cap, str) and raw_cap.strip().lower() == "auto"
        else _int("preflight_max_consecutive_failures_per_host", 3, 1, 50)
    )
    return (
        cap,
        _float("preflight_budget_seconds", 180.0, 10.0, 3600.0),
    )


def _raise_if_registration_cancelled() -> None:
    """Abort the preflight loop when the host (or Ctrl+C) requested a cancel."""
    from ..registration.cancel import RegistrationCancelled, registration_cancel_requested

    if registration_cancel_requested():
        raise RegistrationCancelled()


def _probe_preflight_candidates(
    candidates: list[Any],
    *,
    per_host_limit: int | str,
    budget_seconds: float,
) -> tuple[list[tuple[str, dict]], int, dict[str, int], Exception | None]:
    from ..registration.orchestrator import registration_network_preflight

    total = len(candidates)
    host_totals: dict[str, int] = {}
    for candidate in candidates:
        label = _preflight_host_label(candidate)
        host_totals[label] = host_totals.get(label, 0) + 1

    def limit_for(label: str) -> int:
        if per_host_limit == "auto":
            return max(1, host_totals.get(label, 1))
        return int(per_host_limit)

    limit_desc = f"{per_host_limit} 次" if isinstance(per_host_limit, int) else "按主机候选数自适应"
    started = time.time()
    last_error: Exception | None = None
    host_failures: dict[str, int] = {}
    attempted = 0
    skipped_hosts: dict[str, int] = {}
    successful_routes: list[tuple[str, dict]] = []

    safe_print(f"[*] 注册预检：{total} 个候选路由（单候选上限 {limit_desc}、总预算 {budget_seconds:.0f}s）")

    # Per-host inflight allowance is per_host_limit until the host has a clean
    # round (then the full window); concurrency is across candidates only.
    workers = max(1, min(8, total))
    probed_hosts: set[str] = set()
    pending = list(enumerate(candidates, start=1))

    with ThreadPoolExecutor(max_workers=workers) as executor:
        while pending:
            _raise_if_registration_cancelled()
            batch: list[tuple[int, Any]] = []
            deferred: list[tuple[int, Any]] = []
            in_batch_per_host: dict[str, int] = {}
            timed_out = False
            for index, candidate in pending:
                label = _preflight_host_label(candidate)
                if host_failures.get(label, 0) >= limit_for(label):
                    skipped_hosts[label] = skipped_hosts.get(label, 0) + 1
                    continue
                elapsed_total = time.time() - started
                if elapsed_total > budget_seconds:
                    safe_print(
                        f"[!] 注册预检超时：已用 {elapsed_total:.0f}s / 预算 {budget_seconds:.0f}s，"
                        f"放弃剩余候选（已试 {attempted}/{total}）"
                    )
                    timed_out = True
                    break
                proven = label in probed_hosts and not host_failures.get(label, 0)
                allowance = workers if proven else limit_for(label)
                if in_batch_per_host.get(label, 0) >= allowance or len(batch) >= workers:
                    deferred.append((index, candidate))
                    continue
                in_batch_per_host[label] = in_batch_per_host.get(label, 0) + 1
                batch.append((index, candidate))
            if not batch:
                break
            attempted += len(batch)
            batch_started = time.time()
            futures = {
                executor.submit(registration_network_preflight, candidate, proxy_attempts=2): (
                    index,
                    candidate,
                    _preflight_host_label(candidate),
                )
                for index, candidate in batch
            }
            batch_failures: dict[str, int] = {}
            batch_ok_hosts: set[str] = set()
            probes: dict[int, tuple[str, dict]] = {}
            for future in as_completed(futures):
                _raise_if_registration_cancelled()
                index, candidate, label = futures[future]
                elapsed = time.time() - batch_started
                try:
                    result = future.result()
                except Exception as exc:
                    last_error = exc
                    challenge = CLOUDFLARE_CHALLENGE_MARKER in str(exc)
                    # A Cloudflare refusal is a property of the exit, not a
                    # transient blip: count it as the host's whole allowance.
                    weight = limit_for(label) if challenge else 1
                    batch_failures[label] = batch_failures.get(label, 0) + weight
                    safe_print(
                        f"[!] 注册预检 {index}/{total} {label} "
                        + ("被 Cloudflare 挑战" if challenge else "失败")
                        + f" ({elapsed:.1f}s)：{sanitize_log_text(exc)[:160]}"
                    )
                    continue
                batch_ok_hosts.add(label)
                safe_print(f"[*] 注册预检 {index}/{total} {label} 可用（{elapsed:.1f}s）")
                probes[index] = (str(result.get("proxy") or candidate or "").strip(), result)
            # Settle host counters per batch so completion order cannot flip them.
            for label, failures in batch_failures.items():
                if label not in batch_ok_hosts:
                    host_failures[label] = host_failures.get(label, 0) + failures
            for label in batch_ok_hosts:
                host_failures[label] = 0
            probed_hosts.update(label for _index, _candidate, label in futures.values())
            # Keep candidate order: callers take successful_routes[0] as args.proxy.
            successful_routes.extend(probes[index] for index in sorted(probes))
            pending = [] if timed_out else deferred

    return successful_routes, attempted, skipped_hosts, last_error


def preflight_registration_before_mailbox(args: Any, ctx: RegistrationCommandContext) -> dict:
    """Select a healthy auth route before a paid/disposable mailbox is claimed."""
    candidates = ctx.proxy_pool_values(args) or [None]
    selected_proxy = next(
        (str(candidate).strip() for candidate in candidates if str(candidate or "").strip()),
        None,
    )
    # Keep this before proxy/network checks and mailbox loading.  Browser
    # credentials and cloud-provider proxy ownership are static configuration;
    # a mismatch must not consume a paid mailbox or validate an unrelated route.
    selected_driver = validate_registration_driver_config(
        ctx.runtime_config,
        getattr(args, "registration_driver", None),
        proxy=selected_proxy,
    )
    ensure_batch_sentinel_readiness(ctx.runtime_config, selected_driver)
    if is_remote_browser_driver(selected_driver):
        safe_print(
            f"[*] 注册驱动 {selected_driver} 为云端浏览器，跳过本机网络预检（本机出口不代表云容器出口），直接使用配置代理池"
        )
        return {"ok": True, "skipped": "remote_browser_local_preflight"}
    # Local-launch browsers are measured from this process; remote_browser
    # drivers returned above because local egress is not the container's egress.
    per_host_limit, budget_seconds = _preflight_limits(ctx.runtime_config)
    successful_routes, attempted, skipped_hosts, last_error = _probe_preflight_candidates(
        candidates,
        per_host_limit=per_host_limit,
        budget_seconds=budget_seconds,
    )

    if skipped_hosts:
        summary = ", ".join(f"{host}×{count}" for host, count in sorted(skipped_hosts.items()))
        safe_print(f"[!] 注册预检：以下出口主机连续失败已达上限，剩余候选已跳过：{summary}")
    if successful_routes:
        healthy = list(dict.fromkeys(route for route, _result in successful_routes if route))
        args.proxy_pool = "\n".join(healthy)
        args.proxy = healthy[0] if healthy else None
        safe_print(
            f"[*] 注册预检完成：{len(successful_routes)}/{attempted} 条实测可用，批次只使用通过 OpenAI 边界检查的路由"
        )
        return successful_routes[0][1]
    raise RuntimeError(
        "registration_preflight_failed:no_healthy_route:"
        + (type(last_error).__name__ if last_error is not None else "unknown")
    )
