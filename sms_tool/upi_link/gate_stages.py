"""Pre-exit and checkout pre-check stages extracted from `stages.py`."""

from __future__ import annotations

from typing import Any
from .operations import UpiOperations
from .stage_config import _upi_zero_cache_scheduling, _upi_zero_cache_skip_bad, _upi_zero_eligibility_precheck
from ..payment.upi_zero import in_cooldown as _zero_ineligible_cooldown
from .context import UpiStageContext


def _stage_pre_exit(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Increment 1: India exit selection + checkout admission ──────────
    # Runs before the shared egress gate so the gate validates the exit this
    # selector actually chose (a rotated session), not the pre-rotation one.
    if ops._upi_india_exit_probe_enabled(state.upi_cfg):
        _exit_attempts = ops._upi_india_exit_attempts(state.upi_cfg)
        _exit_timeout = ops._upi_india_exit_timeout(state.upi_cfg)
        state._rc.checkout_proxy = ops._upi_select_india_exit(
            state._rc.checkout_proxy,
            country=state.checkout_country,
            attempts=_exit_attempts,
            timeout=_exit_timeout,
            emit=state.emit,
        )
        state._rc.provider_proxy = ops._upi_select_india_exit(
            state._rc.provider_proxy,
            country=state.checkout_country,
            attempts=_exit_attempts,
            timeout=_exit_timeout,
            emit=state.emit,
        )
        state._rc.approve_proxy = ops._upi_select_india_exit(
            state._rc.approve_proxy,
            country=state.checkout_country,
            attempts=_exit_attempts,
            timeout=_exit_timeout,
            emit=state.emit,
        )
        state.checkout_proxy = str(state._rc.checkout_proxy or "")
        state.provider_proxy = str(state._rc.provider_proxy or "")
        state.approve_proxy = str(state._rc.approve_proxy or "")

    # First point at which the retargeted stage proxies are known, and before
    # Stage 1 creates a Checkout session -- the last moment a misrouted exit
    # can be rejected for the price of one probe instead of a disposable
    # session.
    _egress_failure = ops._upi_assert_egress_contract(state._rc)
    if _egress_failure is not None:
        return _egress_failure
    return None


def _upi_read_zero_cache(state: "UpiStageContext") -> tuple[str, Any]:
    """Read the 0-元 sample for this exit, if the caller provided a proxy state.

    ``proxy_state`` is the shared ``PayPalProxyState``; ``zero_status`` is
    already implemented there (and already *used* by the paypal lane).  The UPI
    lane only ever wrote it.  Errors are swallowed: a cache lookup must never be
    the reason a link is not generated.
    """
    proxy_state = getattr(state, "proxy_state", None)
    reader = getattr(proxy_state, "zero_status", None)
    if reader is None or not state.checkout_proxy:
        return "", None
    try:
        status, amount = reader(state.checkout_proxy, state.checkout_country)
    except Exception:  # noqa: BLE001 - proxy_state is caller-supplied and duck-typed
        # Deliberately broad: ``proxy_state`` is any object the caller injected
        # (``PayPalProxyState`` in production, a fake in tests), and a cache read
        # must never be the reason a link is not generated.
        return "", None
    return str(status or ""), amount


def _upi_precheckout_gate(state: "UpiStageContext") -> Any:
    """Refuse this exit/account *before* a Checkout session is created.

    Two persisted facts can save the whole session:

    * **P1-1** -- the 0-元 sample this exit produced last time. Read on every run
      and reported; acted on only when ``zero_cache_scheduling`` is enabled (a
      30-minute-old sample can be wrong about a rotating exit).
    * **P2** -- the account was already proven unable to produce a 0-元 link
      (``no_free_trial`` under ``require_zero``), for a day.

    Returns the failure dict, or ``None`` when the run may proceed.
    """
    # ── P1-1：0 元缓存以前只写不读 ─────────────────────────────────
    # ``_upi_record_zero_result``（Stage 3 开头）会把「这个出口本轮出的实付金额」
    # 写进 ``PayPalProxyState``，但 UPI 链路从来没有读回来过 —— 同一出口的下一个
    # 账号还得再建一次 Checkout 才能得知它出非 0。
    #
    # 现在每次运行都读并上报；**只有**在本轮要求 0 元且显式开启调度时才据此早退
    # （默认关，与参考实现一致：30 分钟前的样本对一个轮换出口可能是错的）。
    _zero_status, _zero_amount = _upi_read_zero_cache(state)
    if _zero_status:
        state.emit(
            "checkout",
            "0 元缓存: 该出口上次 amount=%s (%s)"
            % (_zero_amount, "出过 0 元" if _zero_status == "ok" else "出的是非 0"),
        )
    if (
        _zero_status == "bad"
        and bool(state.require_zero)
        and _upi_zero_cache_scheduling(state.upi_cfg)
        and _upi_zero_cache_skip_bad(state.upi_cfg)
    ):
        return {
            "ok": False,
            "error": f"zero_cache_bad_exit: exit produced amount={_zero_amount} within the cache TTL",
            "error_code": "zero_cache_bad_exit",
            "payment_method": "upi",
            "amount": _zero_amount,
            "currency": state.payment_currency.upper(),
            "target_country": state.target_country,
            "checkout_country": state.checkout_country,
            "billing_country": state.checkout_country,
            "payment_country": state.payment_country,
        }

    # ── P2：账号级 0 元资格预检 ──────────────────────────────────────
    # 上一轮已经证明这个账号在 ``require_zero`` 下出的是非 0（见
    # ``pipeline._upi_record_attempt_outcome``），就没有必要再为它建一个 Checkout。
    # 参考实现：``upi_extract.py:9011`` / ``fingerprint_store.mark_zero_ineligible``。
    if bool(state.require_zero) and _upi_zero_eligibility_precheck(state.upi_cfg) and state.account_key:
        _cooling, _left = _zero_ineligible_cooldown(state.account_key)
        if _cooling:
            state.emit(
                "checkout",
                f"account marked 0-元 ineligible ({_left:.0f}s left); skipping the Checkout",
            )
            return {
                "ok": False,
                "error": f"zero_ineligible_cached: account cannot produce a zero-amount link ({_left:.0f}s left)",
                "error_code": "zero_ineligible_cached",
                "payment_method": "upi",
                "currency": state.payment_currency.upper(),
                "target_country": state.target_country,
                "checkout_country": state.checkout_country,
                "billing_country": state.checkout_country,
                "payment_country": state.payment_country,
            }
    return None


def _stage_free_trial(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 3: Free trial detection ────────────────────────────────
    state.ft_status = ops._upi_get_free_trial_status(state.init)
    state.amount = state.ft_status["due"]
    state.pm_types = state.ft_status["payment_method_types"]
    state.emit(
        "stripe_init",
        f"free_trial={state.ft_status['has_free_trial']} due={state.amount} coupon={state.ft_status['coupon_name']} upi={state.ft_status['has_upi']}",
    )
    # 0 元缓存：本轮 checkout 代理有没有产出免费试用，记下来供后续批次调度。
    # 必须在 ``require_zero`` 的早退**之前**记——那次失败恰恰是最有价值的
    # 负样本（"这个代理出的是非零"），早退掉就永远学不到。
    ops._upi_record_zero_result(state.proxy_state, state.checkout_proxy, state.checkout_country, state.amount)
    if state.require_zero and not state.ft_status["has_free_trial"]:
        return {
            "ok": False,
            "error": f"no_free_trial: due={state.amount} coupon={state.ft_status['coupon_name']} percent_off={state.ft_status['percent_off']}",
            "error_code": "no_free_trial",
            "payment_method": "upi",
            "cs_id": state.cs_id,
            "amount": state.amount,
            "currency": state.payment_currency.upper(),
            "target_country": state.target_country,
            "checkout_country": state.checkout_country,
            "billing_country": state.checkout_country,
            "payment_country": state.payment_country,
            "coupon_name": state.ft_status["coupon_name"],
            "percent_off": state.ft_status["percent_off"],
        }
    if state.pm_types and not state.ft_status["has_upi"]:
        return {
            "ok": False,
            "error": f"UPI not available for checkout; payment_method_types={state.pm_types}",
            "error_code": "upi_not_available",
            "payment_method": "upi",
            "cs_id": state.cs_id,
            "payment_method_types": state.pm_types,
            "amount": state.amount,
            "currency": state.payment_currency.upper(),
            "target_country": state.target_country,
            "checkout_country": state.checkout_country,
            "billing_country": state.checkout_country,
            "payment_country": state.payment_country,
        }

    return None
