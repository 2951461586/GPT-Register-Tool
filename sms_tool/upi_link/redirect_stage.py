"""Mandate absorption and Stage 7/8 redirect + verify stages extracted from `stages.py`."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
import time
from ..transport import endpoints
from ..payment.pp_link_helpers import DEFAULT_TIMEOUT
from .constants import STRIPE_PAYMENT_PAGE_CONFIRM_URL_T
from .operations import UpiOperations
from .verify import INCONCLUSIVE as UPI_VERIFY_INCONCLUSIVE
from .context import UpiStageContext


def _absorb_mandate(ops: UpiOperations, state: UpiStageContext, *sources: Any) -> bool:
    """在 sources 里找 ``seti_`` SetupIntent 并直连补交 mandate。

    幂等：成功一次即封口；找不到 SetupIntent 时不动。返回 True 表示确实
    发起了补交（调用方据此判断是否值得再轮询一轮），**不代表补交成功**。
    """

    if state.mandate_ok or not state.local_mandate_enabled:
        return False
    setup_intent: Any = {}
    for source in sources:
        candidate = ops._upi_first_value_by_key(source, "setup_intent")
        if isinstance(candidate, Mapping) and str(candidate.get("id") or "").startswith("seti_"):
            setup_intent = candidate
            break
    if not setup_intent:
        return False
    mandate = ops._upi_confirm_local_mandate(
        state.stripe,
        setup_intent=setup_intent,
        pm_id=state.pm_id,
        return_url=state.return_url,
        stripe_pk=state.stripe_pk,
        amount=state.ctx.get("checkout_amount"),
    )
    last_variant = mandate["variants"][-1]["variant"] if mandate["variants"] else "-"
    state.emit(
        "mandate",
        "Stage 6b: SetupIntent mandate %s via %s (%s)"
        % (
            "ok" if mandate["ok"] else "failed",
            last_variant,
            str(mandate.get("error") or "no error")[:160],
        ),
    )
    state.mandate_ok = bool(mandate["ok"])
    if mandate.get("payload"):
        # 让 Stage 7 的 _absorb 吃下 mandate 响应里的 upi:// / 跳转。
        state.approval_data = {**(state.approval_data or {}), "local_mandate": mandate["payload"]}
    return True


def _stage_mandate(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 6b: 直连 SetupIntent 补交 UPI AutoPay mandate ────────────
    # Payment Page 的 confirm 在当前 Checkout 版本上把
    # ``payment_method_options`` 当未知参数丢弃，所以「已批准」的提交也会停在
    # ``requires_payment_method``，而 ``upi://`` 深链只有直连 SetupIntent 再
    # confirm 一次才会出现。参考实现 ``provider_checkout`` 的
    # ``need_setup_recover`` + ``confirm_local_setup_intent``。
    #
    # 时序很关键：批准之前 ``checkout.session.setup_intent`` 是 **null**
    # （2026-09-30 实测），SetupIntent 只在批准之后才出现。所以除了 approve
    # 之后在这里试一次，还要作为 rescue 回调交给 Stage 7 的轮询再补一次。
    # 成功一次即封口。**失败的尝试刻意允许重试**——不能拿「已尝试」当闸门，
    # 否则 Stage 7 的 rescue 会被上一步的失败永久挡掉。
    state.mandate_ok = False

    if not _absorb_mandate(ops, state, state.confirm_data, state.approval_data):
        state.emit(
            "mandate",
            "Stage 6b: no SetupIntent yet (null until approval), rescue wired into the payment-page poll",
        )

    return None


def _redirect_resubmit_with_fresh_pm(ops: UpiOperations, state: UpiStageContext, _payload: Mapping[str, Any]) -> str:
    """``generic_decline`` 后换一个全新 ``pm_`` 再 confirm 同一个 cs_id。

    Stripe 口径下拒的是**这一次支付方式**，不是这个 Checkout Session：
    ``generic_decline`` 属可重试错误（"换卡几乎总能过"），而且"拒卡不需要
    重建整个 Checkout Session，只需要换卡重建 token"。见 blog.caowo.de
    《Stripe protocol payment automation deep dive 2026》§9.1 / §3.5。

    返回新 ``pm_id``（成功）或空串（换 PM / confirm 失败，调用方按原逻辑
    判终态）。固定走「引用已创建 PM」形态：只有这样才能真正**替换**被拒的
    支付方式 —— inline 形态每次提交的都是同一份 ``payment_method_data``。
    Split out of :func:`_stage_redirect` and passed to the poller as
    ``recover_decline`` via a small lambda that binds ``ops`` / ``state``.
    """
    try:
        fresh_pm = ops._upi_create_upi_pm(state.stripe, state.cs_id, state.stripe_pk, state.billing)
    except Exception as exc:
        state.emit("decline_retry", f"fresh payment method failed: {type(exc).__name__}: {exc}")
        return ""
    retry_body = ops._upi_build_confirm_body(
        cs_id=state.cs_id,
        stripe_pk=state.stripe_pk,
        ctx=state.ctx,
        processor_entity=state.processor_entity,
        init_payload=state.init,
        billing=state.billing,
        fingerprint=state.fingerprint,
        pm_id=fresh_pm,
        inline_pm=False,
        return_url=state.return_url,
        payment_method_selection_flow=state.payment_method_selection_flow,
        reference_shape=state.approve_shape == "reference",
    )
    retry_resp = state.stripe.post(
        STRIPE_PAYMENT_PAGE_CONFIRM_URL_T.format(cs_id=state.cs_id),
        data=retry_body,
        timeout=DEFAULT_TIMEOUT,
    )
    ops._upi_dump_http(
        retry_resp,
        "stripe_decline_retry_confirm",
        retry_body,
        "POST",
        STRIPE_PAYMENT_PAGE_CONFIRM_URL_T.format(cs_id=state.cs_id),
        force=retry_resp.status_code >= 400,
    )
    if retry_resp.status_code >= 400:
        state.emit(
            "decline_retry",
            f"fresh pm confirm failed: {retry_resp.status_code} {retry_resp.text[:200]}",
        )
        return ""
    state.pm_id = fresh_pm
    state.confirm_data = retry_resp.json() or {}
    state.emit("decline_retry", f"swapped in {fresh_pm} and re-confirmed the same session")
    return fresh_pm


def _redirect_absorb(ops: UpiOperations, state: UpiStageContext, source: Any) -> None:
    """把一份响应里的跳转 / QR / upi:// 全部吸收进累积态。"""
    if not state.redirect_url:
        candidate = ops._upi_extract_redirect_url(source)
        if candidate:
            state.redirect_url = candidate
    for url in ops._upi_extract_qr_candidates(source):
        kind = ops._upi_qr_image_kind(url)
        if kind == "svg":
            state.qr_data.setdefault("qr_image_url_svg", url)
        elif kind in ("png", "jpg"):
            state.qr_data.setdefault("qr_image_url_png", url)
    for k, v in ops._upi_extract_next_action(source).items():
        if v and (k == "upi_uri" or not state.qr_data.get(k)):
            state.qr_data[k] = v


def _redirect_second_confirm(ops: UpiOperations, state: UpiStageContext) -> None:
    """Re-init + a single second confirm to resolve UPI data when nothing landed.

    Verbatim move of the inline block in :func:`_stage_redirect`; uses
    :func:`_redirect_absorb` for the shared accumulation.
    """
    state.emit("poll", "re-init + second confirm to resolve UPI data")
    try:
        state.refreshed_init = ops._upi_stripe_init(
            state.stripe, state.cs_id, state.stripe_pk, state.fingerprint, state.stripe_js_id
        )
    except Exception as exc:
        state.emit("poll", f"re-init failed (non-fatal): {type(exc).__name__}: {exc}")
        state.refreshed_init = None
    if state.refreshed_init:
        state.init = state.refreshed_init
        state.ctx = ops._upi_rebuild_ctx(state.ctx, state.init, state.fingerprint, state.stripe_js_id)
        _redirect_absorb(ops, state, state.init)
        if not state.redirect_url and not state.qr_data.get("upi_uri"):
            try:
                second_body = ops._upi_build_confirm_body(
                    cs_id=state.cs_id,
                    stripe_pk=state.stripe_pk,
                    ctx=state.ctx,
                    processor_entity=state.processor_entity,
                    init_payload=state.init,
                    billing=state.billing,
                    fingerprint=state.fingerprint,
                    pm_id=state.pm_id,
                    inline_pm=state.inline_pm,
                    return_url=(
                        ops._normalize_hosted_checkout_url(str(state.init.get("stripe_hosted_url") or ""))
                        or state.return_url
                    ),
                    payment_method_selection_flow=state.payment_method_selection_flow,
                    reference_shape=state.approve_shape == "reference",
                )
                second_resp = state.stripe.post(
                    STRIPE_PAYMENT_PAGE_CONFIRM_URL_T.format(cs_id=state.cs_id),
                    data=second_body,
                    timeout=DEFAULT_TIMEOUT,
                )
                ops._upi_dump_http(
                    second_resp,
                    "stripe_second_confirm",
                    second_body,
                    "POST",
                    STRIPE_PAYMENT_PAGE_CONFIRM_URL_T.format(cs_id=state.cs_id),
                    force=second_resp.status_code >= 400,
                )
                if second_resp.status_code < 400:
                    state.confirm_data = second_resp.json() or {}
                    state.emit("poll", "second confirm succeeded, re-extracting")
                    _redirect_absorb(ops, state, state.confirm_data)
            except Exception as exc:
                state.emit("poll", f"second confirm failed (non-fatal): {type(exc).__name__}: {exc}")


def _stage_redirect(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 7: Extract redirect / upi:// URI ───────────────────────
    state.emit("poll", "Stage 7: extracting UPI redirect / QR data")
    state.qr_data = {}
    state.redirect_url = ""

    # First check confirm/approve responses (redirect 优先, QR 补充)
    for state.source in (state.confirm_data, state.approval_data):
        _redirect_absorb(ops, state, state.source)

    def _rescue_mandate(payload: Mapping[str, Any]) -> bool:
        """批准后「SetupIntent 未产出动作」的补交钩子（Stage 7 轮询回调）。

        参考实现 ``need_setup_recover``：先直连补交 mandate，再让轮询继续一轮，
        而不是把同一个 ``generic_decline`` 判成终态拒绝。
        """
        return _absorb_mandate(ops, state, payload, state.confirm_data, state.approval_data)

    # Poll Stripe payment page until a real redirect / QR / upi:// appears.
    #
    # ``_upi_poll_payment_page`` owns its own round/deadline loop (it sleeps
    # between attempts and decides terminal states), so wrapping it in an
    # outer ``for range(poll_max_attempts)`` loop was dead: the old body
    # unconditionally ``break``-ed after the first call, which made
    # ``poll_max_attempts`` a no-op and misattributed the real budget to a
    # parameter nothing read. ``poll_max_attempts`` is now passed *into* the
    # poller, where it bounds the rounds; ``UPI_POLL_TIMEOUT`` remains the
    # wall-clock ceiling for the same loop.
    if not state.redirect_url and not state.qr_data.get("upi_uri"):
        try:
            poll_redirect, poll_qr = ops._upi_poll_payment_page(
                state.stripe,
                state.cs_id,
                state.stripe_pk,
                state.ctx,
                current_pm_id=state.pm_id,
                rescue=_rescue_mandate,
                recover_decline=lambda payload: _redirect_resubmit_with_fresh_pm(ops, state, payload),
                max_attempts=state.poll_max_attempts,
            )
        except Exception as exc:
            if not ops._upi_should_retry_second_confirm(exc):
                raise
            state.emit("poll", f"extraction needs a second confirm: {str(exc)[:160]}")
        else:
            if poll_redirect:
                state.redirect_url = poll_redirect
            for url in poll_qr:
                kind = ops._upi_qr_image_kind(url)
                if kind == "svg":
                    state.qr_data.setdefault("qr_image_url_svg", url)
                elif kind in ("png", "jpg"):
                    state.qr_data.setdefault("qr_image_url_png", url)

    # 补交 mandate 的响应是轮询中途才到的，这里再吸收一次。
    if state.approval_data.get("local_mandate"):
        _redirect_absorb(ops, state, state.approval_data)

    # If still nothing, refresh init and try a second confirm once
    if not state.redirect_url and not state.qr_data.get("upi_uri"):
        _redirect_second_confirm(ops, state)

    # Follow the external redirect to the real instructions page
    if state.redirect_url:
        resolved = ops._upi_resolve_external_redirect(state.stripe, state.redirect_url)
        if resolved and resolved != state.redirect_url:
            state.emit("redirect", f"followed redirect to {resolved[:80]}...")
            state.redirect_url = resolved
        if ops._upi_is_instructions_url(state.redirect_url):
            state.qr_data.setdefault("hosted_instructions_url", state.redirect_url)

    # Hydrate: fetch hosted_instructions_url HTML if no upi:// yet
    state.emit("hydrate", "hydrating UPI QR data from hosted instructions")
    state.qr_data = ops._upi_hydrate_qr_data(state.qr_data, state.provider_proxy, state.fingerprint)

    state.upi_uri = str(state.qr_data.get("upi_uri") or "")
    if not state.upi_uri.startswith("upi://"):
        mobile_auth = str(state.qr_data.get("mobile_auth_url") or "")
        state.upi_uri = mobile_auth if mobile_auth.startswith("upi://") else ""
    state.hosted_url = (
        ops._normalize_hosted_checkout_url(str(state.init.get("stripe_hosted_url") or ""))
        or f"{endpoints.OPENAI_PAY_BASE}/c/pay/{state.cs_id}"
    )
    if not state.redirect_url:
        state.redirect_url = state.hosted_url
    state.expires_at = state.qr_data.get("expires_at") or int(time.time()) + 300

    if state.upi_uri:
        state.emit("done", f"UPI URI extracted: {state.upi_uri[:40]}...")
        state.qr_data_str = state.upi_uri
        state.link_type = "upi_deep_link"
    elif ops._upi_is_instructions_url(state.redirect_url):
        state.emit("done", "hosted UPI instructions page resolved")
        state.qr_data_str = state.redirect_url
        state.link_type = "upi_instructions_url"
    else:
        state.emit("done", "no upi:// URI found, falling back to hosted URL")
        state.qr_data_str = state.redirect_url or state.hosted_url
        state.link_type = "upi_hosted_fallback"

    state.written_qr_path = ops._write_qr_png(state.qr_data_str, state.qr_path or "")
    state.paid_state = {"paid": False, "payment_status": "not_requested"}
    if state.wait_paid:
        state.emit("paid", f"waiting up to {state.paid_timeout:g}s for payment on {state.cs_id[:20]}...")
        state.paid_state = ops._upi_wait_paid(
            state.stripe, cs_id=state.cs_id, stripe_pk=state.stripe_pk, ctx=state.ctx, timeout=state.paid_timeout
        )
        state.emit(
            "paid", f"payment_status={state.paid_state.get('payment_status')} paid={state.paid_state.get('paid')}"
        )

    return None


def _stage_verify(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── 交付前核验（step 8，移植自 upi-zero-link/verify.py）───────────
    # ``hosted_instructions_url`` 在 setup_intent **被拒**时也会返回，所以
    # 「有 URL」不等于「签出了 ₹0 委托」。必须查 intent_state + fam，否则
    # 交出去的是用户打开就看到 ₹1999 付款页的废链。
    # 读不到页面属于「没结论」（inconclusive），不是「链是假的」。
    verify_target = str(state.qr_data.get("hosted_instructions_url") or "")
    if not verify_target and ops._upi_is_instructions_url(state.redirect_url):
        verify_target = state.redirect_url
    link_verified = False
    verification_inconclusive = False
    verification_code = ""
    if verify_target:
        verified, label, verification_code = ops._upi_verify_instructions_verdict(
            verify_target, proxy=state.provider_proxy
        )
        link_verified = bool(verified)
        verification_inconclusive = (not verified) and verification_code in UPI_VERIFY_INCONCLUSIVE
        verification = label if (verified or not verification_inconclusive) else f"inconclusive:{label}"
        state.emit("verify", f"UPI link {'verified' if verified else 'NOT verified'} ({verification})")
    else:
        verification = "no_instructions_url"

    link_result: dict[str, Any] = {
        "ok": True,
        "payment_method": "upi",
        "method": "upi",
        "link_type": state.link_type,
        "url": state.upi_uri or state.redirect_url or state.hosted_url,
        "upi_uri": state.upi_uri,
        "hosted_url": state.hosted_url,
        "instructions_url": state.redirect_url if ops._upi_is_instructions_url(state.redirect_url) else "",
        "qr_data": state.qr_data_str,
        "qr_path": state.written_qr_path,
        "qr_image_url_png": state.qr_data.get("qr_image_url_png", ""),
        "qr_image_url_svg": state.qr_data.get("qr_image_url_svg", ""),
        "expires_at": state.expires_at,
        "cs_id": state.cs_id,
        "processor_entity": state.processor_entity,
        "amount": state.amount,
        "currency": state.payment_currency.upper(),
        "target_country": state.target_country,
        "checkout_country": state.checkout_country,
        "billing_country": state.checkout_country,
        "payment_country": state.payment_country,
        "payment_method_types": state.pm_types,
        "coupon_name": state.ft_status["coupon_name"],
        "approval_ok": state.approval_ok,
        "approval_blocked": state.approval_blocked,
        "paid": bool(state.paid_state.get("paid")),
        "payment_status": str(state.paid_state.get("payment_status") or ""),
        "checkout_ui_mode": state.checkout_ui_mode,
        "checkout_proxy": state.checkout_proxy,
        "provider_proxy": state.provider_proxy,
        "approve_proxy": state.approve_proxy,
        "verification": verification,
        "verification_code": verification_code,
        "link_verified": link_verified,
    }
    if verify_target and not link_verified and not verification_inconclusive:
        # 明确判定为不可交付 —— 但原因分三种，不能一律叫「废链」；
        # 映射与理由归 ``_upi_link_unverified_contract``。
        link_result["ok"] = False
        link_result.update(ops._upi_link_unverified_contract(verification_code, verification))
    return link_result
    return None
