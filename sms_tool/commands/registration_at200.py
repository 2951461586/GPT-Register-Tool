"""AT-200 replenishment loop for registration commands.

Split out of ``commands/registration.py`` (2026-12-20 deep scan D3);
the parent module re-exports every name so the CLI/patch surface is unchanged.
"""

from __future__ import annotations

from ..registration.batch_runner import filter_registered_mailboxes
from ..registration.funnel import combine_registration_funnels
from ..registration.funnel import summarize_registration_funnel
from ..registration.protocol_helpers import _safe_float
from ..registration.protocol_helpers import _safe_int
from .helpers import safe_print
from typing import Any
import json
import os
import time

from .registration_persist import (
    _account_pipeline_timing,
    persist_registration_result,
    registration_pipeline_timing,
)
from .registration_promotion import AsyncPromotionQueue, _promotion_queue_workers
from .registration_contract import RegistrationCommandContext


def registration_phone_pool(args: Any):
    """Create the configured phone pool for registration flows that require SMS."""
    if getattr(args, "no_phone_reuse", False) or getattr(args, "registration_at_only", False):
        return None

    from ..phone.reuse import create_phone_pool, has_phone_reuse_config, print_phone_pool_status

    explicit = bool(getattr(args, "phone_reuse", False))
    auto_enable = has_phone_reuse_config()
    if not explicit and not auto_enable:
        return None

    phone_pool = create_phone_pool(
        max_reuse_count=getattr(args, "max_reuse_count", 0),
        send_cooldown_seconds=getattr(args, "phone_send_cooldown", None),
        source_override=getattr(args, "phone_source", None),
    )
    if not phone_pool.phones:
        if explicit:
            safe_print(
                "[Error] --phone-reuse enabled but no phone numbers configured. Add phone_reuse.smsbower.api_key, SMSBOWER_API_KEY, phone_reuse.phone_pool, or paypal_auto.phone_numbers"
            )
            raise SystemExit(2)
        return None

    if auto_enable and not explicit:
        first = phone_pool.phones[0] if phone_pool.phones else None
        source = first.provider if first else "configured"
        safe_print(f"[*] Auto-enabled phone verification ({source} mode)")
    print_phone_pool_status(phone_pool)
    return phone_pool


def _run_at200_round_batch(
    args: Any,
    base_dir: Any,
    ctx: RegistrationCommandContext,
    mailboxes: list[Any],
    phone_pool: Any,
    round_started: float,
) -> list[Any]:
    """Run one AT-200 replenishment round with background promotion probing."""
    with AsyncPromotionQueue(args, ctx, max_workers=_promotion_queue_workers(args)) as promo_queue:

        def persist_completed_result(_index, result):
            fallback_timing = registration_pipeline_timing(round_started, 0, round_started)
            persist_registration_result(
                args,
                result,
                base_dir,
                ctx,
                pipeline_timing=_account_pipeline_timing(result, fallback_timing),
                promotion_queue=promo_queue,
            )

        return ctx.run_batch(
            count=len(mailboxes),
            proxy=args.proxy,
            proxy_pool=ctx.proxy_pool_values(args),
            mailboxes=mailboxes,
            workers=args.workers,
            phone_pool=phone_pool,
            codex_oauth=False,
            registration_mode=args.registration_mode,
            registration_driver=getattr(args, "registration_driver", None),
            browser_headless=getattr(args, "browser_headless", None),
            enroll_2fa=not getattr(args, "no_2fa", False),
            run_email_func=ctx.run_email,
            on_result=persist_completed_result,
            batch_id=str(getattr(args, "registration_batch_id", "") or "") or None,
        )


def _record_cancelled_mailboxes(mailboxes: list[Any], ctx: Any) -> None:
    """Keep mailboxes a round bought before the cancel was observed."""
    from ..registration.result import record_mailbox_purchase_for_reclaim

    for mailbox in mailboxes:
        record_mailbox_purchase_for_reclaim(
            mailbox,
            failure_class="cancelled",
            error="registration_cancelled",
            config=getattr(ctx, "runtime_config", None),
        )


def run_target_at200(args, base_dir, ctx: RegistrationCommandContext):
    """Bounded ReMail replenishment mode for a stable AT-200 target."""
    from ..registration.cancel import registration_cancel_requested

    if not (getattr(args, "buy_remail_mailbox", False) or getattr(args, "remail_service_mode", None)):
        safe_print("[Error] --target-at200 requires --buy-remail-mailbox or --remail-service-mode")
        raise SystemExit(2)
    target = max(1, _safe_int(args.target_at200 or 1, 1))
    max_purchases = max(target, _safe_int(args.max_mailbox_purchases or target * 2, target * 2))
    max_cost = max(0.0, _safe_float(args.max_remail_cost or 0.0, 0.0))
    if not getattr(args, "registration_batch_id", None):
        args.registration_batch_id = f"target_at200_{time.strftime('%Y%m%d_%H%M%S')}_{os.urandom(3).hex()}"
    original_count = args.count
    purchased = 0
    active = 0
    spent = 0.0
    rounds = []
    halted = False
    promotion_total = 0
    promotion_success = 0
    trial_eligible = 0
    round_funnels = []
    started = time.time()
    phone_pool = ctx.registration_phone_pool(args)
    try:
        while active < target and purchased < max_purchases and not halted:
            if registration_cancel_requested():
                break
            quantity = min(target - active, max_purchases - purchased)
            args.count = quantity
            args.remail_order_round = len(rounds)
            loaded_mailboxes = ctx.load_mailbox_pool(args)
            # Filter before ``purchased`` is incremented.  Skipped mailboxes must
            # not count towards ``max_purchases`` (nor towards ``spent``), and a
            # pool that is entirely registered has to stop the loop -- otherwise
            # every round re-loads the same list and the batch spins without
            # attempting anything.
            mailboxes = filter_registered_mailboxes(loaded_mailboxes)
            if not mailboxes:
                if loaded_mailboxes:
                    safe_print(
                        "[!] Every mailbox in the pool already has a registered account; stopping. "
                        "Add fresh mailboxes, or set registration.skip_registered_mailboxes=false "
                        "to attempt them anyway."
                    )
                break
            purchased += len(mailboxes)
            for mailbox in mailboxes:
                try:
                    spent += float(getattr(mailbox, "price", 0) or 0)
                except (TypeError, ValueError):
                    pass
            if max_cost and spent > max_cost:
                halted = True
                break
            if registration_cancel_requested():
                _record_cancelled_mailboxes(mailboxes, ctx)
                break
            round_started = time.time()
            results = _run_at200_round_batch(args, base_dir, ctx, mailboxes, phone_pool, round_started)
            saved = (
                ctx.save_results(
                    args,
                    results,
                    effective_count=len(mailboxes),
                    base_dir=base_dir,
                    pipeline_started=round_started,
                    mailbox_seconds=0,
                    register_seconds=time.time() - round_started,
                )
                or {}
            )
            gained = int(saved.get("success") or 0)
            active += gained
            _raw_quality: object = saved.get("quality")
            quality: dict = _raw_quality if isinstance(_raw_quality, dict) else {}
            _raw_promotion: object = saved.get("promotion")
            promotion: dict = _raw_promotion if isinstance(_raw_promotion, dict) else {}
            round_funnels.append(
                summarize_registration_funnel(
                    results,
                    attempted=len(mailboxes),
                    promotion=promotion if promotion else None,
                )
            )
            promotion_total += int(promotion.get("total") or 0)
            promotion_success += int(promotion.get("success") or 0)
            trial_eligible += int(promotion.get("trial_eligible") or 0)
            breaker_tripped = any(
                isinstance(item, dict)
                and (
                    str(item.get("error") or "") == "batch_circuit_breaker_open"
                    or bool(item.get("batch_circuit_breaker_tripped"))
                )
                for item in (results or ())
            )
            halted = bool(quality.get("halt_replenishment")) or breaker_tripped
            if breaker_tripped:
                safe_print(
                    "[!] Batch circuit breaker tripped in this round; halting replenishment "
                    "to avoid purchasing additional mailboxes."
                )
            rounds.append(
                {
                    "requested": quantity,
                    "mailboxes": len(mailboxes),
                    "active": gained,
                    "deactivated": int(quality.get("account_deactivated") or 0),
                    "promotion_total": int(promotion.get("total") or 0),
                    "promotion_success": int(promotion.get("success") or 0),
                    "trial_eligible": int(promotion.get("trial_eligible") or 0),
                    "funnel": round_funnels[-1],
                    "halted": halted,
                }
            )
    finally:
        args.count = original_count
    report = {
        "ok": active >= target,
        "batch_id": args.registration_batch_id,
        "total": purchased,
        "success": active,
        "failed": max(0, purchased - active),
        "target_at200": target,
        "active": active,
        "purchased": purchased,
        "max_purchases": max_purchases,
        "estimated_cost": round(spent, 4),
        "max_cost": max_cost,
        "supplier_halted": halted,
        "promotion_total": promotion_total,
        "promotion_success": promotion_success,
        "trial_eligible": trial_eligible,
        "funnel": combine_registration_funnels(round_funnels),
        "elapsed_seconds": round(time.time() - started, 2),
        "rounds": rounds,
    }
    report_path = ctx.runtime_file(f"registration_target_{args.registration_batch_id}.json")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["report_path"] = str(report_path)
    from ..desktop.ipc import emit_result

    emit_result(report, enabled=bool(getattr(args, "desktop_ipc", False)))
    if not report["ok"]:
        raise SystemExit(3)
    return report
