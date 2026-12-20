"""Post-save / batch-end promotion probing for registration commands.

Split out of ``commands/registration.py`` (2026-12-20 deep scan D3);
the parent module re-exports every name so the CLI/patch surface is unchanged.
"""

from __future__ import annotations

from .registration_contract import RegistrationCommandContext, logger

from ..kernel.sanitizer import mask_account
from ..registration.protocol_helpers import _safe_int
from .helpers import safe_print
from .helpers import unique_emails
from collections.abc import Callable
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from typing import Any
import inspect
import threading


def check_registered_promotions(
    emails,
    workers=4,
    proxy=None,
    timeout=20,
    proxy_pool=None,
    *,
    emit_batch_events: bool = True,
    skip_preflight: bool = False,
    on_preflight_done: Callable[[], None] | None = None,
):
    """Probe plan/promotion for saved accounts.

    ``proxy_pool`` is threaded through so this entry point accepts the same
    health-pool rotation as ``commands/accounts.py::check_promotion``. It
    previously had no such parameter, so a pool supplied by the caller was
    silently dropped on this path.
    """
    from ..accounts.promotion_batch import refresh_promotion_statuses
    from ..kernel.sanitizer import sanitize

    targets = unique_emails(emails)
    if not targets:
        report = {
            "ok": True,
            "total": 0,
            "success": 0,
            "failed": 0,
            "trial_eligible": 0,
            "team_trial_eligible": 0,
            "results": [],
        }
        safe_print("[*] Promotion check: no saved successful account to probe.")
        logger.info("promotion check: no saved successful account to probe")
        return report

    safe_print(f"[*] Promotion check: probing {len(targets)} saved successful account(s)...")
    logger.info("promotion check: probing %d saved successful account(s)", len(targets))
    try:
        report = refresh_promotion_statuses(
            emails=targets,
            workers=max(1, _safe_int(workers or 1, 1)),
            proxy=proxy,
            proxy_pool=proxy_pool,
            timeout=max(5, _safe_int(timeout or 20, 20)),
            emit_batch_events=emit_batch_events,
            skip_preflight=skip_preflight,
            on_preflight_done=on_preflight_done,
        )
    except Exception as exc:
        report = {
            "ok": False,
            "total": len(targets),
            "success": 0,
            "failed": len(targets),
            "trial_eligible": 0,
            "team_trial_eligible": 0,
            "results": [],
            "error": str(sanitize(exc)),
        }
        safe_print(f"[!] Promotion check failed: {report['error']}")
        logger.warning("promotion check failed: %s", report["error"])
        return report

    _raw_results: object = report.get("results")
    results: list = _raw_results if isinstance(_raw_results, list) else []
    trial_eligible = _safe_int(report.get("trial_eligible"), 0)
    team_trial_eligible = _safe_int(report.get("team_trial_eligible"), 0)
    report["trial_eligible"] = trial_eligible
    report["team_trial_eligible"] = team_trial_eligible
    safe_print(
        "[*] Promotion check: "
        f"success={_safe_int(report.get('success'), 0)}/{_safe_int(report.get('total'), 0)} "
        f"trial_eligible={trial_eligible} team_trial_eligible={team_trial_eligible}"
    )
    logger.info(
        "promotion check finished: success=%s/%s trial_eligible=%s team_trial_eligible=%s",
        _safe_int(report.get("success"), 0),
        _safe_int(report.get("total"), 0),
        trial_eligible,
        team_trial_eligible,
    )
    for item in results:
        if not isinstance(item, dict):
            continue
        email = str(item.get("email") or "").strip()
        label = str(item.get("promotion_status") or "检测失败").strip()
        safe_print(f"    {mask_account(email)}: {label}")
    return report


_PROMOTION_SUM_KEYS = (
    "total",
    "success",
    "failed",
    "unauthorized",
    "transport_failed",
    "persist_failed",
    "trial_eligible",
    "team_trial_eligible",
)


def merge_promotion_reports(reports):
    """Fold per-account promotion reports into one batch-shaped report.

    ``None`` means nothing was measured, which downstream reads as "not
    checked" rather than "zero eligible".
    """
    rows = [item for item in reports if isinstance(item, Mapping)]
    if not rows:
        return None
    merged: dict[str, Any] = {key: sum(_safe_int(item.get(key), 0) for item in rows) for key in _PROMOTION_SUM_KEYS}
    merged["ok"] = all(bool(item.get("ok")) for item in rows)
    merged["circuit_breaker_tripped"] = any(bool(item.get("circuit_breaker_tripped")) for item in rows)
    merged["results"] = [result for item in rows for result in (item.get("results") or []) if isinstance(result, dict)]
    return merged


def _promotion_callable_kwargs(fn: Callable[..., Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    """Pass optional keyword flags only when ``fn`` accepts them (keeps test doubles compatible)."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return {}
    accepts_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
    if accepts_var_kw:
        return dict(extra)
    return {key: value for key, value in extra.items() if key in params}


def probe_promotion_now(
    args,
    ctx: RegistrationCommandContext,
    email: str,
    *,
    skip_preflight: bool = False,
    on_preflight_done: Callable[[], None] | None = None,
):
    """Probe one account's promotion right after it was saved.

    A fresh access token only lives for minutes (measured 2026-10-11: 12/12
    alive at 1 min, 2/12 at 15 min, 0/13 at 30 min), so a batch-end probe
    reports the early accounts as ``AT失效`` instead of their real status.
    Returns the per-account report, or ``None`` when the probe itself raised.
    """
    extra_candidates: dict[str, Any] = {"emit_batch_events": False, "skip_preflight": skip_preflight}
    if on_preflight_done is not None:
        extra_candidates["on_preflight_done"] = on_preflight_done
    extra = _promotion_callable_kwargs(ctx.check_registered_promotions, extra_candidates)
    try:
        return ctx.check_registered_promotions(
            [email],
            workers=1,
            # Account-health lane: never reuse the signup exit (see the batch-end call).
            proxy=None,
            timeout=max(5, _safe_int(getattr(args, "refresh_timeout", 20) or 20, 20)),
            **extra,
        )
    except Exception as exc:
        logger.warning("immediate promotion check failed: %s", type(exc).__name__)
        return None


def _promotion_queue_workers(args: Any) -> int:
    """Scale post-save promotion concurrency with registration workers (bounded [2, 4])."""
    return max(2, min(4, _safe_int(getattr(args, "workers", 2), 2)))


class AsyncPromotionQueue:
    """Low-concurrency background worker pool for post-save promotion checks.

    Decouples the ~24s per-account promotion probe from the registration worker
    thread so registration throughput is not gated on promotion checks, while
    still probing each account within seconds of creation (while its AT is fresh)
    and folding every completed report into the batch summary on ``drain()``.
    """

    def __init__(self, args: Any, ctx: RegistrationCommandContext, *, max_workers: int = 2) -> None:
        self._args = args
        self._ctx = ctx
        self._max_workers = max(1, min(int(max_workers or 2), 4))
        self._executor: ThreadPoolExecutor | None = None
        self._pending: list[tuple[str, dict[str, Any], Any]] = []
        self._preflight_verified = threading.Event()
        self._preflight_lock = threading.Lock()
        self._preflight_waiters: threading.Event | None = None

    def __enter__(self) -> "AsyncPromotionQueue":
        if getattr(self._args, "check_promotion_after_registration", False):
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers,
                thread_name_prefix="reg-promo",
            )
        return self

    def _run_probe(self, email: str) -> Any:
        while not self._preflight_verified.is_set():
            waiter: threading.Event | None = None
            is_leader = False
            with self._preflight_lock:
                if self._preflight_verified.is_set():
                    break
                if self._preflight_waiters is None:
                    self._preflight_waiters = threading.Event()
                    waiter = self._preflight_waiters
                    is_leader = True
                else:
                    waiter = self._preflight_waiters
            if not is_leader:
                waiter.wait()
                continue

            def _release_after_preflight() -> None:
                self._preflight_verified.set()
                waiter.set()

            try:
                report = probe_promotion_now(
                    self._args,
                    self._ctx,
                    email,
                    skip_preflight=False,
                    on_preflight_done=_release_after_preflight,
                )
                if isinstance(report, Mapping) and report.get("error_code") != "egress_pool_unavailable":
                    self._preflight_verified.set()
                return report
            finally:
                with self._preflight_lock:
                    if self._preflight_waiters is waiter:
                        self._preflight_waiters = None
                waiter.set()
        return probe_promotion_now(self._args, self._ctx, email, skip_preflight=True)

    def submit(self, email: str, marker: dict[str, Any]) -> bool:
        if self._executor is None or not email:
            return False
        future = self._executor.submit(self._run_probe, email)
        self._pending.append((email, marker, future))
        return True

    def drain(self) -> int:
        completed = 0
        for _email, marker, future in self._pending:
            try:
                report = future.result()
            except (OSError, RuntimeError, ValueError, TypeError):
                report = None
            marker["promotion_report"] = report
            completed += 1
        self._pending.clear()
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None
        return completed

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.drain()


def _dispatch_post_save_promotion(
    args: Any,
    ctx: RegistrationCommandContext,
    saved_email: str,
    marker: dict[str, Any],
    promotion_queue: AsyncPromotionQueue | None,
) -> None:
    """Queue post-save promotion probe asynchronously for batches or run inline."""
    marker["promotion_checked"] = True
    if promotion_queue is not None and promotion_queue.submit(saved_email, marker):
        marker["promotion_queued"] = True
    else:
        marker["promotion_report"] = probe_promotion_now(args, ctx, saved_email)
