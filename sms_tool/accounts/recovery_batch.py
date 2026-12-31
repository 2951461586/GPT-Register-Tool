"""测活批量引擎（refresh_local_quota_statuses 及其闭包）——候选1 god file 拆解。

从 ``account_recovery.py``（1530 行）拆出的批处理引擎：线程池、heavy-lane
信号量、每账号/整批截止线、快照持久化与清理、IPC 批事件。恢复策略
（``relogin_codex_account`` 等）仍归 ``account_recovery``。

🔴 引擎对策略层的引用**必须留在函数体内**。这**不是**为了断环：
``account_recovery`` 自 2026-09-22 起已不再反指本模块（PEP 562 兼容再导出
``__getattr__`` 已删，SCC 消失），所以模块级导入在运行期是安全的。
留函数内的理由是**保住 patch 面**：``tests/accounts/test_account_recovery.py:1308``
等用例 patch 的是 ``sms_tool.accounts.account_recovery.CFG``，只有调用期才去
解析 ``account_recovery`` 的模块属性，才读得到被 patch 的值。提升到模块级会让
这些 patch **静默失效**（转而使用真实配置，不报错、不失败）。
同理 ``_clear_promotion_marker_after_probe`` 里的 ``except TypeError`` 分支是
为兼容只接受单参的旧注入替身，不是死代码。
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import queue
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeGuard

from .account_inspection import DEFAULT_INSPECT_SKEW_SECONDS, inspect_accounts_with_runner
from ..registration.retry_guard import RegistrationRetryGuard

logger = logging.getLogger(__name__)


# Probe verdicts from a scan pass that a quota refresh must not re-probe.
# Anything else (unknown / timeout / empty / 检测失败) is transport-shaped and
# gets a fresh probe because the network may have recovered since the scan.
_FRESH_PROBE_DEFINITIVE_STATUSES = {"active", "token_invalid", "account_deactivated"}

# runtime/account_liveness_batches grew without bound (one snapshot per run,
# several per operator day). Keep the newest files -- the WPF panel reads the
# newest snapshot, older ones are crash-history only.
_LIVENESS_SNAPSHOT_KEEP = 20


def _prune_liveness_snapshots(directory, keep: int = _LIVENESS_SNAPSHOT_KEEP, exclude: str = "") -> int:
    """Delete oldest liveness batch snapshots beyond ``keep``. Returns removed count."""
    try:
        files = [p for p in Path(directory).glob("*.json") if p.name != exclude]
    except OSError:
        return 0
    if len(files) <= keep:
        return 0
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for stale in files[keep:]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            continue
    return removed


def _can_relogin(
    relogin_on_401: bool,
    email: str,
    liveness_401: bool,
    probe: Any,
    account: dict[str, Any],
    has_relogin_material: Any,
) -> bool:
    """True when auto-relogin should run for a 401 token or a missing-AT partial_registered row."""
    if not (relogin_on_401 and email) or (isinstance(probe, dict) and probe.get("terminal")):
        return False
    if liveness_401:
        return True
    return (
        isinstance(probe, dict)
        and str(probe.get("error") or "").strip().lower() == "missing_access_token"
        and bool(has_relogin_material(account))
    )


def clear_retry_guard_on_recovery(email: str, cfg: Any) -> None:
    if not email:
        return
    try:
        RegistrationRetryGuard(cfg).record(email, success=True)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("post-relogin retry guard cleanup skipped: %s", exc)


def _probe_is_fresh_definitive(probe: dict[str, Any] | None) -> TypeGuard[dict[str, Any]]:
    if not isinstance(probe, dict) or not probe:
        return False
    return str(probe.get("status") or "").strip().lower() in _FRESH_PROBE_DEFINITIVE_STATUSES


def _proxy_pool_items(raw: Any) -> list[str]:
    """Normalize a list or comma/newline-separated proxy pool string to unique URLs."""
    parts = raw.split(",") if isinstance(raw, str) else (raw or ())
    if isinstance(raw, str) and "\n" in raw:
        parts = raw.replace("\r", "\n").split(",")
    values: list[str] = []
    for item in parts:
        for piece in str(item or "").splitlines():
            cleaned = piece.strip()
            if cleaned and cleaned not in values:
                values.append(cleaned)
    return values


def _relogin_proxy_for_account(
    account: dict[str, Any], *, proxy: str | None, relogin_pool: list[str], index: int
) -> str | None:
    if proxy:
        return proxy
    # No explicit proxy: let relogin_codex_account restore the saved affinity;
    # only round-robin relogin_pool for accounts without saved affinity.
    if (account.get("identity_context") or {}).get("proxy_affinity"):
        return None
    if relogin_pool:
        return relogin_pool[index % len(relogin_pool)]
    return None


def _heavy_lane_slots(max_workers: int) -> int:
    """Capacity of a heavy lane (browser fallback / 401 relogin).

    不变量：**只要 ``max_workers >= 2``，heavy lane 必须严格小于 worker 池**。
    heavy lane 的作用就是给便宜的 HTTP probe 留出余量；一旦它等于池大小，
    慢恢复就能占满所有 worker，semaphore 形同虚设。

    这条不变量现在只约束 **browser** lane（``_liveness_slots``）；relogin lane
    用满整个池 —— 理由见 ``_liveness_slots`` 的 docstring。

    旧公式 ``max(1, min(max_workers, max(2, max_workers // 2)))`` 里的
    ``max(2, ...)`` 下限会在小并发下**反向压过** ``max_workers``：
    ``max_workers=2``（配置默认，见 ``account_health_queue.py:121``）算出来是 2，
    与池相等 —— 默认配置下隔离从来没生效过。

    ``max_workers=1`` 时无法隔离（一个 worker 不可能同时干重活和轻活），返回 1。
    外层的 ``max(1, ...)`` 已经兜住了这个下界，下面的显式分支是**冗余的**
    （等价变异验证时删掉它测试仍全绿）。保留是因为它把"1 个 worker 时不做隔离"
    这个决策写成了代码，也防未来有人改外层下界时静默退化成 0。
    2026-12-16（25 个全 401 账号的测活批次）：heavy lane = 4 把 8 worker 的实际吞吐压在
    4 个并发 relogin 上（386s ≈ 25/4 轮 × 6.25 × ~62s），轻 probe 每次只要 1s，让它
    留一半池子是在浪费。比例改为 3/4（8 → 6 槽），仍然严格小于池大小。
    """
    if max_workers <= 1:
        return 1
    return max(1, min(max_workers - 1, max_workers * 3 // 4))


def _liveness_snapshot_writer(accounts, ordered, run_id, deps):
    """Per-batch snapshot path plus the writer closure the pool calls back into.

    ``deps`` carries the caller's call-time ``account_recovery`` names so a test
    patching them is still seen.
    """
    cfg, _local_quota_accounts, _proxy_pool_for, runtime_file = deps
    snapshot_path = runtime_file(cfg, "account_liveness_batches") / f"{run_id}.json"

    def persist_snapshot(*, terminal: bool = False) -> None:
        _write_liveness_snapshot(snapshot_path, run_id, len(accounts), ordered, terminal=terminal)

    return snapshot_path, persist_snapshot


def _prepare_liveness_targets(emails, *, relogin_on_401: bool, proxy, proxy_pool=None, deps):
    """Accounts to probe, the relogin pool, and a genuine dedicated proxy (if any).

    WPF ``AppendProxyPool`` mirrors ``pool[0]`` into ``--proxy`` alongside the full
    ``--proxy-pool``: treating that mirror as a dedicated proxy pinned every
    account's relogin to one sticky session and disabled ``relogin_pool``.
    """
    cfg, local_quota_accounts, proxy_pool_for, _runtime_file = deps
    if relogin_on_401:
        _refresh_mailbox_quarantine_state()
    accounts = local_quota_accounts(emails)
    explicit_pool = _proxy_pool_items(proxy_pool)
    relogin_pool = list(proxy_pool_for(cfg, "relogin") or []) if relogin_on_401 else []
    for item in explicit_pool:
        if item not in relogin_pool:
            relogin_pool.append(item)
    configured_liveness = [str(x).strip() for x in (proxy_pool_for(cfg, "liveness") or [])]
    pool_members = set(relogin_pool) | set(explicit_pool) | set(configured_liveness)
    clean_proxy = str(proxy or "").strip()
    dedicated_proxy = clean_proxy if clean_proxy and clean_proxy not in pool_members else None
    return accounts, relogin_pool, dedicated_proxy


def _liveness_slots(workers, account_count: int):
    """Worker cap plus the browser/relogin semaphores.

    The relogin lane gets the **whole** pool, the browser lane keeps the
    ``_heavy_lane_slots`` cap.  A measured 2026-12-30 batch (100 accounts, all
    401, 8 workers) finished 73 accounts in the 1680 s budget at 6 relogin slots
    (mean 138 s per relogin) and left 27 ``batch_timeout``; the 2 spare workers
    were blocked on the relogin semaphore for the whole run, so the "keep room
    for cheap probes" isolation only cost throughput -- when every account needs
    a relogin there are no cheap probes to protect.  Browser fallbacks stay
    capped because those launches are the ones that must not fill the pool.
    """
    max_workers = max(1, min(int(workers or 1), 16, account_count or 1))
    return (
        max_workers,
        threading.BoundedSemaphore(_heavy_lane_slots(max_workers)),
        threading.BoundedSemaphore(max_workers),
    )


@dataclass(frozen=True)
class _LivenessBatchContext:
    run_id: str
    total: int
    dedicated_proxy: str | None
    relogin_pool: list[str]
    timeout: int
    relogin_on_401: bool
    relogin_budget: int
    relogin_mode: str
    account_timeout: int
    batch_deadline: float
    fresh_probes: dict[str, dict[str, Any]] | None
    browser_slots: threading.BoundedSemaphore
    relogin_slots: threading.BoundedSemaphore
    deps: dict[str, Any]


def _run_one_liveness_account(index: int, account: dict[str, Any], ctx: _LivenessBatchContext) -> dict[str, Any]:
    d = ctx.deps
    email = str(account.get("email") or "").strip()
    try:
        if time.monotonic() >= ctx.batch_deadline:
            return d["timed_out_health_result"](email, "batch_timeout")
        account_deadline = min(ctx.batch_deadline, time.monotonic() + max(30, int(ctx.account_timeout or 360)))
        probe_timeout = max(5, min(int(ctx.timeout or 30), int(account_deadline - time.monotonic())))
        probe = _probe_account_with_browser_fallback(
            account,
            email=email,
            proxy=ctx.dedicated_proxy,
            probe_timeout=probe_timeout,
            account_deadline=account_deadline,
            fresh_probes=ctx.fresh_probes,
            browser_slots=ctx.browser_slots,
            is_permanently_deactivated=d["is_permanently_deactivated"],
            is_token_revoked_drop=d["is_token_revoked_drop"],
            account_identity=d["account_identity"],
            browser_fetch_for_account=d["browser_fetch_for_account"],
            probe_account_liveness=d["probe_account_liveness"],
            pool_offset=index,
            known_at_invalid=ctx.relogin_on_401 and _known_promotion_at_invalid(account),
        )
        initial_probe = dict(probe)
        initial_status = str(probe.get("quota_status") or probe.get("status") or "unknown")
        liveness_401 = d["probe_is_token_invalid"](probe)
        relogin_eligible = _can_relogin(
            ctx.relogin_on_401, email, liveness_401, probe, account, d["has_relogin_material"]
        )
        if email and ctx.relogin_on_401 and liveness_401:
            d["mark_quota_status"](email, initial_status, quota_result=probe)
        relogin, probe, relogin_attempted, mailbox_auth_invalid, effective_deadline = _run_optional_401_relogin(
            account,
            email=email,
            probe=probe,
            relogin_eligible=relogin_eligible,
            proxy=_relogin_proxy_for_account(
                account, proxy=ctx.dedicated_proxy, relogin_pool=ctx.relogin_pool, index=index
            ),
            relogin_mode=ctx.relogin_mode,
            account_deadline=account_deadline,
            batch_deadline=ctx.batch_deadline,
            relogin_budget=ctx.relogin_budget,
            relogin_slots=ctx.relogin_slots,
            cfg=d["CFG"],
            mailbox_relogin_allowed=d["mailbox_relogin_allowed"],
            relogin_cooldown_active=d["relogin_cooldown_active"],
            relogin_codex_account=d["relogin_codex_account"],
            clear_relogin_failure=d["clear_relogin_failure"],
            record_relogin_failure=d["record_relogin_failure"],
        )
        probe = _apply_post_probe_drop_and_timeout(
            account,
            probe=probe,
            relogin=relogin,
            liveness_401=liveness_401,
            effective_deadline=effective_deadline,
            transient_relogin_modes=d["transient_relogin_modes"],
            looks_account_deactivated=d["looks_account_deactivated"],
            has_relogin_material=d["has_relogin_material"],
            persist_token_revoked_drop=d["persist_token_revoked_drop"],
            probe_is_token_invalid=d["probe_is_token_invalid"],
        )
        result = _finalize_account_probe_result(
            email=email,
            probe=probe,
            relogin=relogin,
            liveness_401=liveness_401,
            relogin_attempted=relogin_attempted,
            mailbox_auth_invalid=mailbox_auth_invalid,
            mark_quota_status=d["mark_quota_status"],
            relogin_failure_quota_status=d["relogin_failure_quota_status"],
            health_status_code=d["health_status_code"],
            initial_probe=initial_probe,
            transient_relogin_modes=d["transient_relogin_modes"],
        )
    except Exception as exc:
        result = _build_probe_exception_result(email, exc)
    _emit_account_batch_event(
        ctx.run_id,
        "account_completed",
        "completed" if result.get("probe_ok") else "failed",
        account_ref=email,
        total=ctx.total,
        detail=str(result.get("quota_status") or "检测完成"),
    )
    return result


def refresh_local_quota_statuses(
    emails: list[str] | None = None,
    workers: int = 4,
    proxy: str | None = None,
    timeout: int = 30,
    relogin_on_401: bool = False,
    relogin_timeout: int = 300,
    relogin_mode: str = "auto",
    batch_timeout: int = 900,
    account_timeout: int = 360,
    fresh_probes: dict[str, dict[str, Any]] | None = None,
    proxy_pool: Any = None,
) -> dict[str, Any]:
    # 策略层与既有助手在调用期经 account_recovery 解析：测试对 account_recovery.* 的
    # patch 才能生效；🔴 不要提升到模块级 —— 理由见本模块 docstring。
    from .account_recovery import (
        CFG,
        _TRANSIENT_RELOGIN_MODES,
        _clear_relogin_failure,
        _has_relogin_material,
        _health_status_code,
        _is_token_revoked_drop,
        _item_is_account_deactivated,
        _local_quota_accounts,
        _looks_account_deactivated,
        _persist_token_revoked_drop,
        _probe_is_token_invalid,
        _record_relogin_failure,
        _relogin_cooldown_active,
        _relogin_failure_quota_status,
        _timed_out_health_result,
        account_identity,
        browser_fetch_for_account,
        is_permanently_deactivated,
        mailbox_relogin_allowed,
        mark_quota_status,
        probe_account_liveness,
        proxy_pool_for,
        relogin_codex_account,
        runtime_file,
    )

    deps = (CFG, _local_quota_accounts, proxy_pool_for, runtime_file)
    accounts, relogin_pool, dedicated_proxy = _prepare_liveness_targets(
        emails, relogin_on_401=relogin_on_401, proxy=proxy, proxy_pool=proxy_pool, deps=deps
    )
    run_id = uuid.uuid4().hex
    _emit_account_batch_event(run_id, "batch_started", "running", total=len(accounts), detail="账号测活开始")
    max_workers, browser_slots, relogin_slots = _liveness_slots(workers, len(accounts))
    batch_deadline = time.monotonic() + max(30, int(batch_timeout or 900))
    relogin_budget = max(30, int(relogin_timeout or timeout or 300))
    ordered: list[dict[str, Any] | None] = [None] * len(accounts)
    snapshot_path, persist_snapshot = _liveness_snapshot_writer(accounts, ordered, run_id, deps)
    ctx = _LivenessBatchContext(
        run_id=run_id,
        total=len(accounts),
        dedicated_proxy=dedicated_proxy,
        relogin_pool=relogin_pool,
        timeout=timeout,
        relogin_on_401=relogin_on_401,
        relogin_budget=relogin_budget,
        relogin_mode=relogin_mode,
        account_timeout=account_timeout,
        batch_deadline=batch_deadline,
        fresh_probes=fresh_probes,
        browser_slots=browser_slots,
        relogin_slots=relogin_slots,
        deps={
            "CFG": CFG,
            "account_identity": account_identity,
            "browser_fetch_for_account": browser_fetch_for_account,
            "clear_relogin_failure": _clear_relogin_failure,
            "has_relogin_material": _has_relogin_material,
            "health_status_code": _health_status_code,
            "is_permanently_deactivated": is_permanently_deactivated,
            "is_token_revoked_drop": _is_token_revoked_drop,
            "looks_account_deactivated": _looks_account_deactivated,
            "mailbox_relogin_allowed": mailbox_relogin_allowed,
            "mark_quota_status": mark_quota_status,
            "persist_token_revoked_drop": _persist_token_revoked_drop,
            "probe_account_liveness": probe_account_liveness,
            "probe_is_token_invalid": _probe_is_token_invalid,
            "relogin_codex_account": relogin_codex_account,
            "relogin_cooldown_active": _relogin_cooldown_active,
            "relogin_failure_quota_status": _relogin_failure_quota_status,
            "record_relogin_failure": _record_relogin_failure,
            "timed_out_health_result": _timed_out_health_result,
            "transient_relogin_modes": _TRANSIENT_RELOGIN_MODES,
        },
    )

    def run(index: int, account: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return index, _run_one_liveness_account(index, account, ctx)

    _preload_liveness_worker_imports()
    return _finish_liveness_run(
        accounts=accounts,
        ordered=ordered,
        run_id=run_id,
        snapshot_path=snapshot_path,
        run_fn=run,
        persist_snapshot=persist_snapshot,
        max_workers=max_workers,
        batch_timeout=batch_timeout,
        timed_out_health_result=_timed_out_health_result,
        item_is_account_deactivated=_item_is_account_deactivated,
        probe_is_token_invalid=_probe_is_token_invalid,
        looks_account_deactivated=_looks_account_deactivated,
    )


def _finish_liveness_run(
    *,
    accounts,
    ordered,
    run_id,
    snapshot_path,
    run_fn,
    persist_snapshot,
    max_workers,
    batch_timeout,
    timed_out_health_result,
    item_is_account_deactivated,
    probe_is_token_invalid,
    looks_account_deactivated,
):
    """Run the worker pool, persist the terminal snapshot and build the summary."""
    _execute_liveness_pool(
        accounts=accounts,
        ordered=ordered,
        max_workers=max_workers,
        batch_timeout=batch_timeout,
        run_fn=run_fn,
        persist_snapshot_fn=persist_snapshot,
        timed_out_health_result_fn=timed_out_health_result,
    )
    results = [item for item in ordered if item is not None]
    persist_snapshot(terminal=True)
    _prune_liveness_snapshots(snapshot_path.parent, exclude=snapshot_path.name)
    return _build_liveness_batch_summary(
        results=results,
        accounts=accounts,
        run_id=run_id,
        snapshot_path=snapshot_path,
        item_is_account_deactivated=item_is_account_deactivated,
        probe_is_token_invalid=probe_is_token_invalid,
        looks_account_deactivated=looks_account_deactivated,
    )


def _write_liveness_snapshot(
    snapshot_path: Path,
    run_id: str,
    total_accounts: int,
    ordered: list[dict[str, Any] | None],
    *,
    terminal: bool = False,
) -> None:
    rows = [item for item in ordered if item is not None]
    timed_out_rows = [item for item in rows if _item_timed_out(item)]
    payload = {
        "run_id": run_id,
        "total": total_accounts,
        "completed": max(0, len(rows) - len(timed_out_rows)),
        "unfinished": len(timed_out_rows) + max(0, total_accounts - len(rows)),
        "partial": bool(timed_out_rows or len(rows) < total_accounts),
        "terminal": bool(terminal),
        "updated_at": int(time.time()),
        "results": rows,
    }
    try:
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        temp = snapshot_path.with_suffix(snapshot_path.suffix + ".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        temp.replace(snapshot_path)
    except OSError as exc:
        logger.warning("liveness snapshot persist failed run_id=%s: %s", run_id, exc)


def _known_promotion_at_invalid(account: dict[str, Any]) -> bool:
    """True when the newest stored evidence is a promotion-probe 401 for the AT.

    ``--quota-auto-relogin`` batches used to spend one ``/wham/usage`` probe per
    account only to re-learn the 401 the promotion check had already recorded
    (measured 2026-12-16: 25/25 accounts were promotion ``auth_invalid``). A
    later AT probe (quota / account scan) newer than the promotion marker could
    mean the marker is stale, so it is not trusted and the probe still runs.
    """
    if not isinstance(account, dict):
        return False
    raw_promotion = account.get("promotion")
    promotion = raw_promotion if isinstance(raw_promotion, dict) else {}
    state = str(account.get("promotion_state") or promotion.get("state") or "").strip().lower()
    if state != "auth_invalid":
        return False
    marker_ts = _as_epoch(account.get("promotion_updated_at")) or _as_epoch(promotion.get("updated_at"))
    if marker_ts <= 0:
        return False
    raw_quota = account.get("quota")
    quota = raw_quota if isinstance(raw_quota, dict) else {}
    raw_scan = account.get("account_scan")
    scan = raw_scan if isinstance(raw_scan, dict) else {}
    probe_ts = max(
        _as_epoch(account.get(key)) for key in ("quota_updated_at", "account_scan_updated_at", "scan_updated_at")
    )
    probe_ts = max(probe_ts, _as_epoch(quota.get("updated_at")), _as_epoch(scan.get("updated_at")))
    return probe_ts <= marker_ts


def _as_epoch(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _known_at_invalid_probe() -> dict[str, Any]:
    """Probe result for an account whose AT is already known to be 401."""
    return {
        "ok": False,
        "mode": "local",
        "status": "token_invalid",
        "quota_status": "401失效",
        "wham_usage": None,
        "status_code": 401,
        "error": "promotion_at_invalid_marker",
        "proxy_source": "promotion_marker",
    }


def _probe_account_with_browser_fallback(
    account: dict[str, Any],
    *,
    email: str,
    proxy: str | None,
    probe_timeout: int,
    account_deadline: float,
    fresh_probes: dict[str, dict[str, Any]] | None,
    browser_slots: threading.BoundedSemaphore,
    is_permanently_deactivated: Any,
    is_token_revoked_drop: Any,
    account_identity: Any,
    browser_fetch_for_account: Any,
    probe_account_liveness: Any,
    pool_offset: int = 0,
    known_at_invalid: bool = False,
) -> dict[str, Any]:
    if is_permanently_deactivated(account):
        return {
            "ok": False,
            "mode": "local",
            "status": "account_deactivated",
            "quota_status": "account_deactivated",
            "error": "account_deactivated",
            "terminal": True,
        }
    if is_token_revoked_drop(account):
        return {
            "ok": False,
            "mode": "local",
            "status": "token_invalid",
            "quota_status": "401失效",
            "error": "token_revoked_unrecoverable",
            "terminal": True,
        }
    fresh = (fresh_probes or {}).get(str(email).strip().lower())
    if _probe_is_fresh_definitive(fresh):
        probe = {**fresh, "probe_source": "scan_reuse"}
    elif known_at_invalid:
        probe = _known_at_invalid_probe()
    else:
        probe = _probe_liveness_with_retries(
            account, proxy=proxy, timeout=probe_timeout, browser_fetch=None, pool_offset=pool_offset
        )
    if not isinstance(probe, dict):
        probe = {
            "ok": False,
            "status": "unknown",
            "quota_status": "检测失败",
            "error": "invalid_probe_result",
        }
    browser_identity = account_identity(account).get("browser_identity") or {}
    if browser_identity and _needs_browser_fallback(probe):
        if not _browser_fallback_available(str(browser_identity.get("driver") or "")):
            return {**probe, "browser_fallback": "dependency_missing"}
        remaining = max(0.0, account_deadline - time.monotonic())
        if remaining > 0.0 and browser_slots.acquire(timeout=remaining):
            try:
                fallback_timeout = max(5, min(int(probe_timeout), int(remaining), _BROWSER_FALLBACK_BUDGET_SECONDS))
                with browser_fetch_for_account(account, proxy=proxy, timeout=fallback_timeout) as browser_fetch:
                    if browser_fetch is not None:
                        browser_probe = probe_account_liveness(
                            account,
                            proxy=proxy,
                            timeout=probe_timeout,
                            browser_fetch=browser_fetch,
                        )
                        if browser_probe.get("ok") or int(browser_probe.get("status_code") or 0) != 0:
                            probe = browser_probe
                    else:
                        probe = {**probe, "browser_fallback": "unavailable"}
            finally:
                browser_slots.release()
        else:
            probe = {**probe, "browser_fallback": "concurrency_limited"}
    return probe


def _run_optional_401_relogin(
    account: dict[str, Any],
    *,
    email: str,
    probe: dict[str, Any],
    relogin_eligible: bool,
    proxy: str | None,
    relogin_mode: str,
    account_deadline: float,
    batch_deadline: float,
    relogin_budget: int,
    relogin_slots: threading.BoundedSemaphore,
    cfg: Any,
    mailbox_relogin_allowed: Any,
    relogin_cooldown_active: Any,
    relogin_codex_account: Any,
    clear_relogin_failure: Any,
    record_relogin_failure: Any,
) -> tuple[dict[str, Any], dict[str, Any], bool, bool, float]:
    effective_deadline = account_deadline
    relogin_attempted = False
    mailbox_auth_invalid = False
    relogin: dict[str, Any] = {}
    if relogin_eligible and not mailbox_relogin_allowed(email):
        relogin = {"ok": False, "mode": "disabled", "error": "mailbox_pool_repair_required"}
    elif relogin_eligible and relogin_cooldown_active(account):
        relogin = {"ok": False, "mode": "cooldown", "error": "relogin_cooldown"}
    elif relogin_eligible and time.monotonic() < account_deadline:
        queue_remaining = max(0.0, batch_deadline - time.monotonic())
        # Do not queue on the relogin semaphore for the entire batch budget: one
        # slow relogin wave used to hold queued accounts until batch_timeout.
        queue_wait = min(queue_remaining, max(30.0, float(relogin_budget or 300)))
        if queue_wait > 0.0 and relogin_slots.acquire(timeout=queue_wait):
            try:
                if time.monotonic() >= batch_deadline:
                    return relogin, probe, False, False, effective_deadline
                relogin_attempted = True
                relogin_deadline = min(batch_deadline, time.monotonic() + relogin_budget)
                effective_deadline = relogin_deadline
                relogin = relogin_codex_account(
                    account,
                    proxy=proxy,
                    timeout=max(30, int(relogin_deadline - time.monotonic())),
                    mode=relogin_mode,
                )
                if relogin.get("ok"):
                    probe = dict(relogin.get("probe") or {})
                    if email:
                        try:
                            _clear_promotion_marker_after_probe(email)
                        except (OSError, RuntimeError, ValueError, TypeError) as exc:
                            logger.debug("post-relogin cleanup skipped: %s", exc)
                        try:
                            clear_relogin_failure(email)
                        except (OSError, RuntimeError, ValueError, TypeError) as exc:
                            logger.debug("post-relogin cleanup skipped: %s", exc)
                        if probe.get("ok"):
                            clear_retry_guard_on_recovery(email, cfg)
                elif relogin:
                    record_relogin_failure(email, relogin)
                mailbox_auth_invalid = str(relogin.get("error") or "") == "mailbox_auth_invalid"
            finally:
                relogin_slots.release()
        else:
            relogin = {"ok": False, "mode": "concurrency_limited", "error": "relogin_concurrency_limited"}
    return relogin, probe, relogin_attempted, mailbox_auth_invalid, effective_deadline


def _apply_post_probe_drop_and_timeout(
    account: dict[str, Any],
    *,
    probe: dict[str, Any],
    relogin: dict[str, Any],
    liveness_401: bool,
    effective_deadline: float,
    transient_relogin_modes: Any,
    looks_account_deactivated: Any,
    has_relogin_material: Any,
    persist_token_revoked_drop: Any,
    probe_is_token_invalid: Any,
) -> dict[str, Any]:
    if (
        liveness_401
        and not probe.get("ok")
        and not relogin.get("ok")
        and not relogin.get("terminal")
        and not looks_account_deactivated(relogin)
        and str(relogin.get("mode") or "") not in transient_relogin_modes
        and not has_relogin_material(account)
    ):
        try:
            if persist_token_revoked_drop(account):
                probe = {**probe, "dropped": "token_revoked"}
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.debug("persist token_revoked drop failed: %s", exc)
    if (
        time.monotonic() >= effective_deadline
        and not probe.get("ok")
        and not probe_is_token_invalid(probe)
        and not probe.get("terminal")
        and str(probe.get("status") or "") != "account_deactivated"
    ):
        probe = {**probe, "status": "timeout", "error": probe.get("error") or "account_timeout"}
    return probe


def _build_probe_exception_result(email: str, exc: Exception) -> dict[str, Any]:
    return {
        "ok": False,
        "email": email,
        "quota_status": "检测失败",
        "probe": {"ok": False, "error": str(exc)[:200]},
        "probe_ok": False,
        "persisted": False,
        "health_status": "probe_failed",
        "liveness_401": False,
        "relogin_attempted": False,
        "mailbox_auth_invalid": False,
    }


def _liveness_worker(
    pending: deque[tuple[int, dict[str, Any]]],
    done: queue.Queue[tuple[int, dict[str, Any]]],
    guard: threading.Lock,
    stop: threading.Event,
    deadline: float,
    run_fn: Any,
) -> None:
    while not stop.is_set():
        with guard:
            if not pending:
                return
            index, account = pending.popleft()
        if time.monotonic() >= deadline:
            return
        out_index, result = run_fn(index, account)
        done.put((out_index, result))


def _collect_liveness_results(
    *,
    accounts: list[dict[str, Any]],
    ordered: list[dict[str, Any] | None],
    done: queue.Queue[tuple[int, dict[str, Any]]],
    pending: deque[tuple[int, dict[str, Any]]],
    workers: list[threading.Thread],
    deadline: float,
    persist_snapshot_fn: Any,
) -> int:
    completed = 0
    while completed < len(accounts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            index, result = done.get(timeout=min(remaining, 1.0))
        except queue.Empty:
            if not pending and not any(thread.is_alive() for thread in workers):
                break
            continue
        completed += 1
        ordered[index] = result
        persist_snapshot_fn()
    return completed


def _mark_liveness_batch_timeout(
    accounts: list[dict[str, Any]],
    ordered: list[dict[str, Any] | None],
    timed_out_health_result_fn: Any,
) -> None:
    for index in range(len(accounts)):
        if ordered[index] is None:
            ordered[index] = timed_out_health_result_fn(
                str(accounts[index].get("email") or "").strip(), "batch_timeout"
            )


def _preload_liveness_worker_imports() -> None:
    """Import, on the calling thread, the modules the worker threads load lazily.

    Measured 2026-12-29 (three stalls: 14:23, 14:53, 16:18): with 8 workers the
    probe's browser fallback (``camoucat`` -> numpy) and the 401 relogin path
    (``paypal.proxy`` -> ``sms_payment_rs._native`` PyO3) started loading two
    different C extensions at the same instant; every worker parked in
    ``ExtensionFileLoader.create_module`` / ``_ModuleLock`` and the batch sat in
    ``_collect_liveness_results``' ``done.get()`` until ``batch_timeout``.

    Doing the first import here serializes it: workers afterwards only hit
    ``sys.modules``. The paypal half lives in ``account_recovery`` because that
    module already owns the ``paypal.proxy`` import edge (lane coupling). A
    missing optional browser stack is tolerated -- the browser fallback raises
    its own ``browser_dependency_missing`` at the point of use, not up front.
    """
    from .account_recovery import preload_relogin_imports
    from ..registration_drivers import browser_flow as _browser_flow  # noqa: F401  (browser fallback)
    from ..registration_drivers.external_sessions import create_browser_session  # noqa: F401

    preload_relogin_imports()
    # A dead host GPU makes camoucat's launch probe burn its 30 s default
    # (measured 50-150 s per attempt on 2026-12-29) before the fallback gives
    # up; bound it once here so no worker can spend the account budget waiting
    # for a probe that cannot pass. An operator-set value still wins.
    os.environ.setdefault("CAMOUCAT_GPU_PROBE_TIMEOUT_S", str(_BROWSER_GPU_PROBE_TIMEOUT_SECONDS))
    try:
        # numpy first: camoucat pulls it in, and loading the 20 MB OpenBLAS DLL
        # on its own keeps the DLL load out of the camoucat import cascade.
        import numpy as _numpy  # noqa: F401
        from camoucat.fingerprints import Screen  # noqa: F401  # pyright: ignore[reportMissingImports]
        from camoucat.sync_api import Camoucat  # noqa: F401  # pyright: ignore[reportMissingImports]
    except ImportError:
        logger.debug("liveness preload skipped camoucat (not installed)")


def _execute_liveness_pool(
    *,
    accounts: list[dict[str, Any]],
    ordered: list[dict[str, Any] | None],
    max_workers: int,
    batch_timeout: int,
    run_fn: Any,
    persist_snapshot_fn: Any,
    timed_out_health_result_fn: Any,
) -> None:
    """Run account work on daemon threads so an expired batch never blocks exit.

    ``ThreadPoolExecutor`` workers are non-daemon: ``shutdown(wait=False)`` returns,
    but interpreter shutdown still joins them, so a batch that hit its deadline kept
    the process alive until the desktop's 30-minute command timeout killed it
    (exit code -1, no payload — measured 2026-12-28 on 账号测活(95)). Daemon workers
    let the caller exit the moment the summary is emitted; the stuck OTP polls die
    with the process, and the unfinished accounts are already marked ``batch_timeout``.
    """
    deadline = time.monotonic() + max(30, int(batch_timeout or 900))
    pending: deque[tuple[int, dict[str, Any]]] = deque(enumerate(accounts))
    done: queue.Queue[tuple[int, dict[str, Any]]] = queue.Queue()
    guard = threading.Lock()
    stop = threading.Event()
    workers = [
        threading.Thread(
            target=_liveness_worker,
            args=(pending, done, guard, stop, deadline, run_fn),
            name=f"liveness-worker-{slot}",
            daemon=True,
        )
        for slot in range(max(1, min(max_workers, len(accounts) or 1)))
    ]
    for thread in workers:
        thread.start()
    completed = _collect_liveness_results(
        accounts=accounts,
        ordered=ordered,
        done=done,
        pending=pending,
        workers=workers,
        deadline=deadline,
        persist_snapshot_fn=persist_snapshot_fn,
    )
    stop.set()
    if completed < len(accounts):
        _mark_liveness_batch_timeout(accounts, ordered, timed_out_health_result_fn)
        persist_snapshot_fn()


_SKIPPABLE_RELOGIN_ERRORS = frozenset({"missing_refresh_token", "missing_session_cookie"})


def _relogin_failure_detail(relogin: dict[str, Any] | None, fallback_status: str) -> str:
    """Extract a concise, desktop-visible failure reason when relogin does not succeed."""
    if not isinstance(relogin, dict) or relogin.get("ok"):
        return ""
    attempts = relogin.get("attempts")
    if isinstance(attempts, list):
        email_otp_errors = [
            str(item.get("error") or "").strip()
            for item in attempts
            if isinstance(item, dict)
            and not item.get("skipped")
            and str(item.get("mode") or "") == "chatgpt_email_otp"
            and str(item.get("error") or "").strip()
        ]
        chosen = email_otp_errors[-1] if email_otp_errors else ""
        if not chosen:
            for item in attempts:
                if not isinstance(item, dict) or item.get("skipped"):
                    continue
                err = str(item.get("error") or "").strip()
                if err and err not in _SKIPPABLE_RELOGIN_ERRORS:
                    chosen = err
                    break
        if chosen:
            return (
                f"{fallback_status}:{chosen}"[:200]
                if fallback_status and fallback_status not in chosen
                else chosen[:200]
            )
    err = str(relogin.get("error") or "").strip()
    if err and err != "all_relogin_methods_failed":
        return err[:200]
    return str(fallback_status or err or "relogin_failed").strip()[:200]


def _item_timed_out(item: dict[str, Any]) -> bool:
    return bool(
        item.get("timed_out")
        or str(item.get("health_status") or "") in {"batch_timeout", "account_timeout", "probe_timeout"}
        or str((item.get("probe") or {}).get("status") or "") == "timeout"
    )


def _finalize_account_probe_result(
    *,
    email: str,
    probe: dict[str, Any],
    relogin: dict[str, Any] | None,
    liveness_401: bool,
    relogin_attempted: bool,
    mailbox_auth_invalid: bool,
    mark_quota_status: Any,
    relogin_failure_quota_status: Any,
    health_status_code: Any,
    initial_probe: dict[str, Any] | None = None,
    transient_relogin_modes: Any = ("cooldown", "concurrency_limited"),
) -> dict[str, Any]:
    status = str(probe.get("quota_status") or probe.get("status") or "未知")
    failure_error = ""
    transient_relogin = bool(
        relogin and not relogin.get("ok") and str(relogin.get("mode") or "") in set(transient_relogin_modes or ())
    )
    if relogin and not relogin.get("ok") and not transient_relogin:
        status = relogin_failure_quota_status(relogin)
        failure_error = _relogin_failure_detail(relogin, status)
    if email and transient_relogin:
        # Relogin never ran (cooldown or semaphore queue timeout): never write
        # 'relogin_failed' or flip quota.last_result; keep initial 401 verdict.
        try:
            persisted = mark_quota_status(email, status, quota_result=None)
        except TypeError:
            persisted = mark_quota_status(email, status)
    elif email:
        if failure_error:
            try:
                persisted = mark_quota_status(email, status, quota_result=probe, failure_error=failure_error)
            except TypeError:
                persisted = mark_quota_status(email, status, quota_result=probe)
        else:
            persisted = mark_quota_status(email, status, quota_result=probe)
    else:
        persisted = False
    if email and isinstance(probe, dict) and probe.get("ok"):
        _clear_promotion_marker_after_probe(email)
    probe_ok = bool(probe.get("ok"))
    return {
        "ok": probe_ok,
        "email": email,
        "quota_status": status,
        "probe": probe,
        **({"initial_probe": initial_probe} if initial_probe is not None else {}),
        **({"relogin": relogin} if relogin else {}),
        "probe_ok": probe_ok,
        "persisted": bool(persisted),
        "health_status": health_status_code(probe, relogin),
        "liveness_401": bool(liveness_401),
        "relogin_attempted": bool(relogin_attempted),
        "mailbox_auth_invalid": bool(mailbox_auth_invalid),
    }


def _build_liveness_batch_summary(
    *,
    results: list[dict[str, Any]],
    accounts: list[dict[str, Any]],
    run_id: str,
    snapshot_path: Path,
    item_is_account_deactivated: Any,
    probe_is_token_invalid: Any,
    looks_account_deactivated: Any,
) -> dict[str, Any]:
    # Mutually exclusive verdict buckets so counts sum to len(results):
    # ok -> deactivated -> timed_out -> at_invalid (unrecovered 401) -> other_failed.
    def _is_deactivated(item: dict[str, Any]) -> bool:
        return bool(item_is_account_deactivated(item))

    def _is_timed_out(item: dict[str, Any]) -> bool:
        return _item_timed_out(item)

    def _is_unrecovered_401(item: dict[str, Any]) -> bool:
        return bool(item.get("liveness_401")) or probe_is_token_invalid(item.get("probe"))

    def _is_other_failed(item: dict[str, Any]) -> bool:
        return not (item.get("probe_ok") or _is_deactivated(item) or _is_timed_out(item) or _is_unrecovered_401(item))

    success = sum(1 for item in results if item.get("probe_ok"))
    persisted = sum(1 for item in results if item.get("persisted"))
    account_deactivated = sum(1 for item in results if not item.get("probe_ok") and _is_deactivated(item))
    timed_out = sum(
        1 for item in results if not item.get("probe_ok") and not _is_deactivated(item) and _is_timed_out(item)
    )
    at_invalid = sum(
        1
        for item in results
        if not item.get("probe_ok")
        and not _is_deactivated(item)
        and not _is_timed_out(item)
        and _is_unrecovered_401(item)
    )
    other_failed = sum(1 for item in results if _is_other_failed(item))
    probe_failed = other_failed
    relogin_results = [relogin for item in results if isinstance((relogin := item.get("relogin")), dict)]
    relogin_success = sum(1 for item in relogin_results if item.get("ok"))
    relogin_deactivated = sum(1 for item in relogin_results if looks_account_deactivated(item))
    mailbox_auth_invalid = sum(1 for item in results if item.get("mailbox_auth_invalid"))
    relogin_attempted = sum(1 for item in results if item.get("relogin_attempted"))
    detail = "正常 {ok}/{total}，AT失效 {at_invalid}，掉号 {deactivated}，超时 {timed_out}".format(
        ok=success,
        total=len(results),
        at_invalid=at_invalid,
        deactivated=account_deactivated,
        timed_out=timed_out,
    )
    if other_failed:
        detail += f"，其他失败 {other_failed}"
    _emit_account_batch_event(
        run_id,
        "batch_completed",
        "completed",
        total=len(results),
        detail=detail,
    )
    initial_at_401 = sum(1 for item in results if item.get("liveness_401"))
    return {
        "ok": success == len(results) and len(results) == len(accounts),
        "mode": "local",
        "total": len(results),
        "completed": len(results) - timed_out,
        "success": success,
        "failed": len(results) - success,
        "persisted": persisted,
        "persist_failed": sum(1 for item in results if not item.get("persisted") and not _is_timed_out(item)),
        "at_invalid": at_invalid,
        "initial_at_401": initial_at_401,
        "account_deactivated": account_deactivated,
        "other_failed": other_failed,
        "probe_failed": probe_failed,
        "relogin_attempted": relogin_attempted,
        "relogin_success": relogin_success,
        "relogin_failed": len(relogin_results) - relogin_success,
        "relogin_account_deactivated": relogin_deactivated,
        "liveness_401": initial_at_401,
        "mailbox_auth_invalid": mailbox_auth_invalid,
        "results": results,
        "timed_out": timed_out,
        "batch_timed_out": sum(1 for item in results if item.get("health_status") == "batch_timeout"),
        "account_timed_out": sum(1 for item in results if item.get("health_status") == "account_timeout"),
        "partial": len(results) < len(accounts) or timed_out > 0 or other_failed > 0,
        "unfinished": timed_out + max(0, len(accounts) - len(results)),
        "snapshot_path": str(snapshot_path),
    }


def _probe_liveness_with_retries(
    account: dict[str, Any],
    *,
    proxy: str | None,
    timeout: int,
    browser_fetch: Any = None,
    pool_offset: int = 0,
) -> dict[str, Any]:
    """Retry transport-only failures across the ordered liveness candidates."""
    from .account_recovery import (
        CFG,
        is_transient_transport_error,
        liveness_probe_candidates,
        probe_account_liveness,
        proxy_pool_for,
    )

    configured = proxy_pool_for(CFG, "liveness")
    candidates = liveness_probe_candidates(
        account,
        proxy=proxy,
        configured=configured,
        pool_offset=pool_offset,
    )
    last: dict[str, Any] = {}
    for candidate, source in candidates:
        last = probe_account_liveness(account, proxy=candidate, timeout=timeout, browser_fetch=browser_fetch)
        if isinstance(last, dict) and candidate is not None:
            last["proxy_source"] = source
        if int(last.get("status_code") or 0) != 0 or last.get("ok"):
            return last
        if not is_transient_transport_error(last.get("error")):
            return last
    return last


#: One browser-fallback attempt is capped at this many seconds. On a host whose
#: GPU probe never answers (measured 2026-12-29: the camoucat launch failed
#: after 50-150 s) the fallback used to eat the whole 120 s account budget
#: before it returned ``browser_fallback: unavailable``.
_BROWSER_FALLBACK_BUDGET_SECONDS = 20

#: Value ``_preload_liveness_worker_imports`` sets for
#: ``CAMOUCAT_GPU_PROBE_TIMEOUT_S`` when the operator has not: the camoucat
#: launch waits 30 s by default for a WebGL answer a dead GPU never gives.
_BROWSER_GPU_PROBE_TIMEOUT_SECONDS = 8

#: Driver -> module that has to be importable before the browser fallback can
#: open anything. Remote drivers never reach the fallback
#: (``browser_fetch_for_account`` yields ``None`` for them) and external-service
#: drivers have no local dependency to check.
_BROWSER_FALLBACK_MODULES = {"camoucat": "camoucat", "playwright": "playwright"}


def _browser_fallback_available(driver: str) -> bool:
    """True when the driver's local browser stack is installed.

    A missing dependency used to fail inside ``browser_fetch_for_account`` after
    the browser budget was already spent; checking here turns it into an
    instant, explicit ``browser_fallback: dependency_missing``.
    """
    module = _BROWSER_FALLBACK_MODULES.get(str(driver or "").strip().lower())
    if not module:
        return True
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def _needs_browser_fallback(probe: dict[str, Any]) -> bool:
    """Return true only for auth/challenge failures a browser can address."""
    if not isinstance(probe, dict) or probe.get("ok"):
        return False
    try:
        status_code = int(probe.get("status_code") or 0)
    except (TypeError, ValueError):
        status_code = 0
    if status_code in {0, 401, 403} or str(probe.get("status") or "").strip().lower() in {"unknown", "token_invalid"}:
        return True
    error = str(probe.get("error") or "").lower()
    return any(marker in error for marker in ("cloudflare", "challenge", "cf-", "invalid_probe_result"))


def _clear_promotion_marker_after_probe(email: str) -> None:
    """Clear a stale promotion 401 while remaining compatible with test seams."""
    from .account_recovery import clear_stale_promotion_at_marker

    try:
        clear_stale_promotion_at_marker(email, verified_at=int(time.time()))
    except TypeError:
        # Older injected test doubles only accept the original email argument.
        try:
            clear_stale_promotion_at_marker(email)
        except (OSError, RuntimeError, ValueError, TypeError) as exc:
            logger.debug("clear promotion marker fallback failed: %s", exc)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("clear promotion marker failed: %s", exc)


def _refresh_mailbox_quarantine_state() -> None:
    """Prune records for credentials removed or replaced in the repaired pool."""
    try:
        from ..mailbox.router import load_mailbox_pool

        load_mailbox_pool()
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("refresh mailbox quarantine state skipped: %s", exc)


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
                "domain": "account_scan",
                "run_id": run_id,
                "account_ref": account_ref,
                "stage": stage,
                "status": status,
                "total": int(total or 0),
                "detail": detail,
            }
        )
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.debug("account batch event emit skipped: %s", exc)


def inspect_accounts(
    emails: list[str] | None = None,
    *,
    workers: int = 4,
    proxy: str | None = None,
    proxy_pool: str | list[str] | None = None,
    timeout: int = 30,
    skew_seconds: int = DEFAULT_INSPECT_SKEW_SECONDS,
    relogin_on_401: bool = True,
    relogin_timeout: int | None = None,
    relogin_mode: str = "auto",
    batch_timeout: int | None = None,
    account_timeout: int | None = None,
    refresh_promotion: bool = True,
) -> dict[str, Any]:
    """Lightweight offline-triage account inspection backed by ``refresh_local_quota_statuses``."""
    return inspect_accounts_with_runner(
        emails=emails,
        refresh_quota_fn=refresh_local_quota_statuses,
        workers=workers,
        proxy=proxy,
        proxy_pool=proxy_pool,
        timeout=timeout,
        skew_seconds=skew_seconds,
        relogin_on_401=relogin_on_401,
        relogin_timeout=relogin_timeout,
        relogin_mode=relogin_mode,
        batch_timeout=batch_timeout,
        account_timeout=account_timeout,
        refresh_promotion=refresh_promotion,
    )
