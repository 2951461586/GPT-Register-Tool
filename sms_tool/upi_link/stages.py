"""Upi QR link stage body, moved verbatim out of `pipeline.py` (2026-10-03).

The 1138-line body of the former `pipeline._generate_upi_qr_link_once` lives here
unchanged; every module-level callable it used to resolve is now reached through
`ops.<name>`, where `ops` is an :class:`~sms_tool.upi_link.operations.UpiOperations`
bundle assembled by `pipeline._build_upi_operations()` **at call time**.  That is
what keeps the historical `monkeypatch.setattr(pipeline, "<name>", ...)` seams in
the tests working after the split.

Only `pipeline` imports this module; it re-exports nothing.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
import json
import time
import uuid
from ..transport import endpoints

from ..payment.checkout_contract import PLUS_TRIAL_CAMPAIGN_ID

from ..kernel.timeouts import CHATGPT_TIMEOUT
from ..payment.pp_link_helpers import DEFAULT_STRIPE_PK

from .constants import (
    STRIPE_PAYMENT_PAGE_CONFIRM_URL_T,
    UPI_CHECKOUT_APPROVE_URL,
    UPI_CHECKOUT_CONFIRM_URL,
    UPI_CHECKOUT_URL,
    UPI_SENTINEL_APPROVAL_FLOW,
)
from .operations import UpiOperations
from .stage_config import (
    _upi_trial_period_days,
    _upi_zero_mode,
)

from .context import UpiStageContext


from .gate_stages import (
    _stage_pre_exit as _stage_pre_exit,
    _upi_read_zero_cache as _upi_read_zero_cache,
    _upi_precheckout_gate as _upi_precheckout_gate,
    _stage_free_trial as _stage_free_trial,
)
from .tax_stages import (
    _stage_tax_customer as _stage_tax_customer,
    _stage_repeat_tax as _stage_repeat_tax,
)
from .redirect_stage import (
    _absorb_mandate as _absorb_mandate,
    _stage_mandate as _stage_mandate,
    _redirect_resubmit_with_fresh_pm as _redirect_resubmit_with_fresh_pm,
    _redirect_absorb as _redirect_absorb,
    _redirect_second_confirm as _redirect_second_confirm,
    _stage_redirect as _stage_redirect,
    _stage_verify as _stage_verify,
)


def _int_or(value: Any, default: int) -> int:
    """Parse an int defensively (config values arrive as strings too)."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _stage_checkout(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 1: ChatGPT checkout ────────────────────────────────────
    state.emit(
        "checkout",
        f"Stage 1: using {ops.redact_proxy_text(state.checkout_proxy or 'DIRECT', state.checkout_proxy)} for UPI checkout (ui_mode={state.checkout_ui_mode})",
    )
    _gate = _upi_precheckout_gate(state)
    if _gate is not None:
        return _gate
    state.cs = ops._upi_new_chatgpt_session(
        state.checkout_proxy,
        state.fingerprint,
        state.device_id,
        state.session_token,
        state.cookie_header,
    )
    state.cs.headers.update(
        {
            "Authorization": f"Bearer {state.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Referer": endpoints.CHATGPT_ORIGIN,
            # 网关路由头（参考实现在请求级传；本 session 只打这一个
            # 端点，放 session 头等价且不破坏 FakeSession.post 签名）
            "x-openai-target-path": "/backend-api/payments/checkout",
            "x-openai-target-route": "/backend-api/payments/checkout",
        }
    )
    state.risk = ops._upi_capture_risk_context(
        state.cs,
        access_token=state.access_token,
        device_id=state.device_id,
        page_url=ops._upi_promo_page_url(),
        fingerprint=state.fingerprint,
        proxy=state.checkout_proxy,
        session_token=state.session_token,
        use_browser=state.browser_rail,
        sentinel_flow=ops._upi_ensure_checkout_flow(),
    )
    state.cs.headers.update(state.risk.headers(account_id=ops._upi_account_id_from_token(state.access_token)))
    state.checkout_sentinel_headers = ops._upi_sentinel_headers(
        state.cs,
        state.device_id,
        state.checkout_proxy,
        flow=ops._upi_ensure_checkout_flow(),
        supplied_token=state.risk.sentinel_tokens.get(ops._upi_ensure_checkout_flow(), ""),
        fingerprint=state.fingerprint,
        page_url=ops._upi_promo_page_url(),
    )
    state.cs.headers.update(state.checkout_sentinel_headers)
    ops._upi_sentinel_ping(state.cs, proxy=state.checkout_proxy, referer=endpoints.CHATGPT_ORIGIN)
    checkout_body: dict[str, Any] = {
        "entry_point": "all_plans_pricing_modal",
        "plan_name": "chatgptplusplan",
        "billing_details": {"country": state.checkout_country, "currency": state.currency},
        "promo_campaign": {"promo_campaign_id": PLUS_TRIAL_CAMPAIGN_ID, "is_coupon_from_query_param": False},
        "checkout_ui_mode": state.checkout_ui_mode,
    }
    # P2 ``zero_mode``：优惠 campaign 只是把金额压到 0 的一种办法。
    # ``trial`` 追加真实试用期；``momo`` 再补一份完整账单资料（MoMologic 流程）。
    _zero_mode = _upi_zero_mode(state.upi_cfg)
    if _zero_mode in {"trial", "momo"}:
        checkout_body["subscription_data"] = {"trial_period_days": _upi_trial_period_days()}
        state.emit("checkout", f"zero_mode={_zero_mode}: trial_period_days={_upi_trial_period_days()}")
    if _zero_mode == "momo":
        checkout_body["billing_details"].update(
            {
                "name": str(state.billing.get("name") or ""),
                "email": str(state.billing.get("email") or ""),
            }
        )
    r = state.cs.post(UPI_CHECKOUT_URL, json=checkout_body, timeout=CHATGPT_TIMEOUT)
    ops._upi_dump_http(r, "chatgpt_checkout", checkout_body, "POST", UPI_CHECKOUT_URL, force=r.status_code >= 400)
    if r.status_code == 401:
        return {
            "ok": False,
            "error": "access_token invalid or expired (401)",
            "error_code": "checkout_unauthorized",
            "payment_method": "upi",
        }
    if r.status_code >= 400:
        return {
            "ok": False,
            "error": f"checkout failed: {r.status_code} {r.text[:300]}",
            "error_code": "checkout_failed",
            "payment_method": "upi",
        }
    state.checkout_data = r.json() or {}
    state.cs_id = str(state.checkout_data.get("checkout_session_id") or state.checkout_data.get("id", "") or "")
    # Accept both rails the backend can pick: ``cs_*`` (Stripe payment_pages,
    # custom) and ``oaics_*`` (deferred-intent Elements). The prefix is the
    # reliable signal; the response's checkout_ui_mode string can disagree.
    if not state.cs_id.startswith(("cs_", "oaics_")):
        return {
            "ok": False,
            "error": f"checkout response missing cs_id: {json.dumps(state.checkout_data, ensure_ascii=False)[:200]}",
            "error_code": "checkout_bad_response",
            "payment_method": "upi",
        }
    state.stripe_pk = state.checkout_data.get("publishable_key") or DEFAULT_STRIPE_PK
    state.processor_entity = state.checkout_data.get("processor_entity") or (
        "openai_llc" if state.checkout_country == "US" else "openai_ie"
    )
    state.emit("checkout", f"checkout success: cs_id={state.cs_id}")
    state.is_oaics = state.cs_id.startswith("oaics_")
    # ``UpiStageContext`` already declares every one of these fields, so an
    # inline annotation here is rejected by pyright
    # (``reportInvalidTypeForm``: an attribute target cannot be annotated inside
    # a function body). The assignment alone keeps the declared type.
    state._oaics_state = {}
    if state.is_oaics:
        # oaics_ sessions carry a CustomerSession secret instead of a
        # Checkout client secret; refresh the authenticated state once so
        # the deferred-intent rail sees the authoritative method list.
        state.checkout_ui_mode = "deferred"
        state._oaics_state = ops._upi_fetch_oaics_state(
            state.cs,
            state.access_token,
            cs_id=state.cs_id,
            processor_entity=state.processor_entity,
            proxy=state.checkout_proxy,
        )
        state.emit(
            "oaics",
            f"oaics_ session: state refreshed ({len(state._oaics_state)} keys)"
            if state._oaics_state
            else "oaics_ session: state unavailable",
        )

    return None


def _stage_stripe_init(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 2: Stripe init (custom mode) ───────────────────────────
    state.emit(
        "stripe_init",
        f"Stage 2: using {ops.redact_proxy_text(state.provider_proxy or 'DIRECT', state.provider_proxy)} for Stripe init",
    )
    state.stripe = ops._new_session(state.provider_proxy)
    ops._upi_apply_fingerprint(state.stripe, state.fingerprint)
    state.stripe_js_id = uuid.uuid4().hex
    if ops._env_bool("UPI_STRIPE_FINGERPRINT", True):
        # Stripe.js 在任何业务请求之前先向 m.stripe.com/6 登记设备指纹；
        # 「从未登记过」是 Radar 能直接看出来的异常（文档 §7.1）。
        ops._upi_register_stripe_fingerprint(state.stripe, state.stripe_js_id, state.fingerprint)
    if state.is_oaics:
        customer_session_secret = str(
            state.checkout_data.get("customer_session_client_secret")
            or state.checkout_data.get("customer_session_secret")
            or (
                state._oaics_state.get("customer_session_client_secret")
                if isinstance(state._oaics_state, Mapping)
                else ""
            )
            or (state._oaics_state.get("customer_session_secret") if isinstance(state._oaics_state, Mapping) else "")
            or ""
        )
        if not customer_session_secret:
            return {
                "ok": False,
                "error": "oaics_ checkout missing customer_session_client_secret",
                "error_code": "oaics_prerequisites_missing",
                "payment_method": "upi",
                "cs_id": state.cs_id,
            }
        state.init = ops._upi_elements_session(
            state.stripe,
            stripe_pk=state.stripe_pk,
            amount=(state._oaics_state.get("amount") if isinstance(state._oaics_state, Mapping) else 0),
            stripe_js_id=state.stripe_js_id,
            customer_session_secret=customer_session_secret,
            fingerprint=state.fingerprint,
        )
        if not state.init:
            return {
                "ok": False,
                "error": "oaics_ elements session negotiation failed",
                "error_code": "oaics_elements_failed",
                "payment_method": "upi",
                "cs_id": state.cs_id,
            }
    else:
        state.init = ops._upi_stripe_init(
            state.stripe, state.cs_id, state.stripe_pk, state.fingerprint, state.stripe_js_id
        )
    state.ctx = ops._upi_build_ctx(state.init, state.fingerprint, state.stripe_js_id)
    # Stripe's passive hCaptcha token cannot be forged offline; a confirm
    # without it is answered later at the payment-setup stage with
    # ``setup_attempt_failed`` / ``generic_decline``. Solve it here (once)
    # and let ``_upi_build_confirm_body`` emit the fields.
    _passive = ops._upi_passive_captcha_fields(
        state.init,
        proxy=state.provider_proxy or state.checkout_proxy,
        locale=str(state.fingerprint.get("locale") or "en-US"),
    )
    if _passive is not None:
        state.ctx["passive_captcha"] = _passive
    # Prefer the Stripe identifiers the live browser actually used so the
    # confirm request stays consistent with the page that minted them.
    for _key in ("guid", "muid", "sid"):
        if state.risk.stripe_ids.get(_key) and not state.ctx.get(_key):
            state.ctx[_key] = state.risk.stripe_ids[_key]
    state.emit("stripe_init", "init success, analyzing free trial...")
    if state.require_server_upi_mandate:
        state.mandate = ops._upi_server_mandate(state.init)
        state.emit(
            "mandate",
            "server mandate_options="
            + ("present" if state.mandate else "missing")
            + (f" end_date={state.mandate.get('end_date')}" if state.mandate else ""),
        )

    return None


def _stage_cpmt(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 3b: cpmt bypass ────────────────────────────────────────
    # When Checkout advertises a UPI custom payment method, prefer the
    # ChatGPT-side confirm+start rail. It avoids the Stripe SetupIntent
    # stage entirely, which is the known source of generic_decline.
    cpm_id = ops._upi_custom_payment_method_id(state.checkout_data.get("custom_payment_methods"))
    if cpm_id:
        state.emit("cpmt", f"Checkout advertises UPI custom method {cpm_id}; using the no-SetupIntent rail")
        return ops._upi_run_cpmt_flow(
            state.cs,
            access_token=state.access_token,
            cs_id=state.cs_id,
            cpm_id=cpm_id,
            processor_entity=state.processor_entity,
            amount=state.amount,
            payment_currency=state.payment_currency,
            target_country=state.target_country,
            checkout_country=state.checkout_country,
            payment_country=state.payment_country,
            device_id=state.device_id,
            checkout_proxy=state.checkout_proxy,
            qr_path=state.qr_path or "",
        )

    return None


def _stage_oaics(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 3c: OAICS / deferred rail ─────────────────────────────
    # An ``oaics_`` session has no Stripe Checkout client secret; its
    # confirm is the reference's two-step ``/v1/confirmation_tokens`` ->
    # ChatGPT ``/checkout/confirm`` sequence, and only that rail accepts
    # the UPI mandate acceptance fields. See ``_upi_run_oaics_flow`` for
    # the measured reachability caveat.
    if state.is_oaics:
        state.emit("oaics", "OAICS rail: confirmation_tokens -> chatgpt confirm -> payment_intent confirm")
        return ops._upi_run_oaics_flow(
            state.stripe,
            state.cs,
            access_token=state.access_token,
            device_id=state.device_id,
            cs_id=state.cs_id,
            stripe_pk=state.stripe_pk,
            processor_entity=state.processor_entity,
            billing=state.billing,
            fingerprint=state.fingerprint,
            ctx=state.ctx,
            elements=state.init if isinstance(state.init, Mapping) else {},
            oaics_state=state._oaics_state,
            amount=state.amount,
            payment_currency=state.payment_currency,
            target_country=state.target_country,
            checkout_country=state.checkout_country,
            payment_country=state.payment_country,
            checkout_proxy=state.checkout_proxy,
            provider_proxy=state.provider_proxy,
            approve_proxy=state.approve_proxy,
            qr_path=state.qr_path,
            wait_paid=state.wait_paid,
            paid_timeout=state.paid_timeout,
        )

    return None


def _stage_confirm(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 5: Stripe confirm ──────────────────────────────────────
    state.pm_id = ""
    if state.inline_pm:
        state.emit("stripe_confirm", "Stage 5: Stripe confirm with inline UPI payment method")
    else:
        state.pm_id = ops._upi_create_upi_pm(state.stripe, state.cs_id, state.stripe_pk, state.billing)
        state.emit("stripe_confirm", f"Stage 5: Stripe confirm referencing pm={state.pm_id}")

    state.return_url = (
        ops._normalize_hosted_checkout_url(str(state.init.get("stripe_hosted_url") or ""))
        or f"{endpoints.CHATGPT_BASE}/checkout/{state.processor_entity}/{state.cs_id}"
    )
    confirm_body = ops._upi_build_confirm_body(
        cs_id=state.cs_id,
        stripe_pk=state.stripe_pk,
        ctx=state.ctx,
        processor_entity=state.processor_entity,
        init_payload=state.init,
        billing=state.billing,
        fingerprint=state.fingerprint,
        pm_id=state.pm_id,
        inline_pm=state.inline_pm,
        return_url=state.return_url,
        payment_method_selection_flow=state.payment_method_selection_flow,
        reference_shape=state.approve_shape == "reference",
    )
    confirm_resp, confirm_fingerprint = ops._upi_post_with_degrade(
        state.stripe,
        STRIPE_PAYMENT_PAGE_CONFIRM_URL_T.format(cs_id=state.cs_id),
        data=confirm_body,
        fingerprint=state.fingerprint,
        stage="stripe_confirm",
    )
    if ops._upi_is_403(confirm_resp) and confirm_fingerprint:
        # 降级重试成功后，后续阶段（approve / 二次 confirm）必须沿用同一套
        # 身份，否则又回到「confirm 用 chrome124、approve 用 chrome136」的
        # 自相矛盾状态。
        state.fingerprint = dict(confirm_fingerprint)
        ops._upi_apply_fingerprint(state.stripe, state.fingerprint)
        state.emit("stripe_confirm", "adopted degraded fingerprint for subsequent stages")
    if confirm_resp.status_code >= 400:
        state.emit("stripe_confirm", f"confirm failed: {confirm_resp.status_code} {confirm_resp.text[:300]}")
        return ops._upi_hosted_fallback_result(
            cs_id=state.cs_id,
            processor_entity=state.processor_entity,
            init=state.init,
            amount=state.amount,
            payment_currency=state.payment_currency,
            target_country=state.target_country,
            checkout_country=state.checkout_country,
            payment_country=state.payment_country,
            pm_types=state.pm_types,
            checkout_proxy=state.checkout_proxy,
            provider_proxy=state.provider_proxy,
            approve_proxy=state.approve_proxy,
            checkout_ui_mode=state.checkout_ui_mode,
            qr_path=state.qr_path,
            warning=f"stripe_confirm_failed: {confirm_resp.status_code}",
        )
    state.confirm_data = confirm_resp.json() or {}
    state.emit("stripe_confirm", "confirm success")
    # SetupIntent 失败判读（旧实现完全没有这一步）
    ops._upi_raise_if_setup_intent_blocked(state.confirm_data, "stripe confirm", current_pm_id=state.pm_id)

    return None


def _approve_via_browser(ops: UpiOperations, state: UpiStageContext) -> None:
    """Headless-browser approve rail (same-session observation).

    Sets ``state.approval_ok`` / ``state.approval_data`` on success; a no-op
    otherwise. Split out of :func:`_stage_approve`; the caller keeps the
    ``browser_rail and not approval_ok`` guard.
    """
    state.emit("approve", "Stage 6: headless browser approve (same-session observation)")
    browser_approve = ops._upi_browser_approve(
        access_token=state.access_token,
        session_token=state.session_token,
        device_id=state.device_id,
        proxy=state.approve_proxy,
        fingerprint=state.fingerprint,
        processor_entity=state.processor_entity,
        cs_id=state.cs_id,
    )
    state.emit(
        "approve",
        "browser approve: ok=%s result=%s obs=%s error=%s"
        % (
            browser_approve["ok"],
            browser_approve["result"] or "unknown",
            "yes" if browser_approve["observation"] else "no",
            str(browser_approve["error"] or "none")[:120],
        ),
    )
    if browser_approve["ok"]:
        state.approval_ok = True
        state.approval_data = {"result": "approved", "via": "headless_browser"}


def _approve_run_slices(
    ops: UpiOperations,
    state: UpiStageContext,
    approve_session: Any,
    *,
    cycle: int,
    cycles: int,
    per_cycle: int,
    attempt_no: int,
    blocked_count: int,
) -> tuple[int, int]:
    """Run up to ``per_cycle`` approve POSTs on one session; return updated counters.

    Verbatim move of the inner ``for _slice`` loop from :func:`_stage_approve`;
    mutates ``state.approval_ok`` / ``state.approval_data`` exactly as before.
    """
    for _slice in range(1, per_cycle + 1):
        if state.approval_ok:
            break
        attempt_no += 1
        try:
            approve_resp = approve_session.post(
                UPI_CHECKOUT_APPROVE_URL,
                json={"checkout_session_id": state.cs_id, "processor_entity": state.processor_entity},
                headers={
                    "x-openai-target-path": "/backend-api/payments/checkout/approve",
                    "x-openai-target-route": "/backend-api/payments/checkout/approve",
                },
                timeout=CHATGPT_TIMEOUT,
            )
            ops._upi_dump_http(
                approve_resp,
                f"chatgpt_approve_{attempt_no:02d}",
                {"checkout_session_id": state.cs_id, "processor_entity": state.processor_entity},
                "POST",
                UPI_CHECKOUT_APPROVE_URL,
                force=approve_resp.status_code >= 400,
            )
            if approve_resp.status_code < 400:
                approve_json = approve_resp.json() or {}
                result = str(approve_json.get("result", "")).lower()
                if result == "approved":
                    state.emit(
                        "approve",
                        f"approved on attempt {attempt_no} (cycle {cycle}/{cycles})",
                    )
                    state.approval_ok = True
                    state.approval_data = approve_json
                    break
                if result == "blocked":
                    blocked_count += 1
                    state.emit("approve", f"attempt {attempt_no}: blocked, rotating risk context")
                    ops._upi_apply_approve_risk(
                        approve_session,
                        state.risk,
                        state.access_token,
                        state.device_id,
                        state.approve_proxy,
                        state.fingerprint,
                        state.payment_country,
                        checkout_sentinel=state.checkout_sentinel_headers,
                        approve_shape=state.approve_shape,
                    )
                    if state.approve_shape == "reference":
                        # 复用 checkout Sentinel 时重试是空操作：同一份
                        # 上下文只会再拿到一个 blocked。把预算留给下一轮
                        # 的新会话（有 cycles 时）或直接收尾。
                        state.emit(
                            "approve",
                            f"cycle {cycle}/{cycles}: blocked under the reused Sentinel; "
                            "no fresh context left in this cycle",
                        )
                        break
                    if _slice < per_cycle:
                        time.sleep(ops._approve_backoff(attempt_no, state.approve_backoff_cap))
                    continue
                state.approval_data = approve_json
            elif attempt_no % 10 == 0:
                state.emit(
                    "approve",
                    f"attempt {attempt_no}/{state.max_approve_attempts}: status={approve_resp.status_code}",
                )
        except Exception as ex:
            if attempt_no % 10 == 0:
                state.emit("approve", f"attempt {attempt_no} exception: {type(ex).__name__}: {ex}")
        if _slice < per_cycle:
            time.sleep(ops._approve_backoff(attempt_no, state.approve_backoff_cap))
    return attempt_no, blocked_count


def _approve_one_cycle(
    ops: UpiOperations,
    state: UpiStageContext,
    *,
    cycle: int,
    cycles: int,
    per_cycle: int,
    attempt_no: int,
    blocked_count: int,
) -> tuple[int, int]:
    """One approve cycle: fresh session + Sentinel, optional confirm, then slices.

    Returns the updated ``(attempt_no, blocked_count)``. Verbatim move of the
    per-cycle body from :func:`_stage_approve`.
    """
    approve_session = ops._upi_new_chatgpt_session(
        state.approve_proxy,
        state.fingerprint,
        state.device_id,
        state.session_token,
        state.cookie_header,
    )
    approve_session.headers.update(
        {
            "Authorization": f"Bearer {state.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Referer": f"{endpoints.CHATGPT_BASE}/checkout/{state.processor_entity}/{state.cs_id}",
        }
    )
    # The approval endpoint is risk-gated: it needs the same deployment
    # attestation, signed observation and frontend markers as Checkout,
    # plus a fresh checkout_session_approval Sentinel. Attach the full
    # The approval endpoint is risk-gated: re-capture the browser-issued
    # observation on the Checkout page so approve does not replay the
    # create-stage context (which the risk engine rejects).
    if state.browser_rail and not state.approval_ok:
        state.risk = ops._upi_capture_risk_context(
            approve_session,
            access_token=state.access_token,
            device_id=state.device_id,
            page_url=f"{endpoints.CHATGPT_BASE}/checkout/{state.processor_entity}/{state.cs_id}",
            fingerprint=state.fingerprint,
            proxy=state.approve_proxy,
            session_token=state.session_token,
            use_browser=True,
            sentinel_flow=UPI_SENTINEL_APPROVAL_FLOW,
        )
    ops._upi_apply_approve_risk(
        approve_session,
        state.risk,
        state.access_token,
        state.device_id,
        state.approve_proxy,
        state.fingerprint,
        state.payment_country,
        checkout_sentinel=state.checkout_sentinel_headers,
        approve_shape=state.approve_shape,
    )
    # The reference rail never calls /checkout/confirm (it answers 400
    # "This endpoint is only for internal checkout sessions"); skip it in
    # reference shape so the approve session is not primed by a 4xx.
    if state.approve_shape != "reference":
        try:
            confirm_chatgpt = approve_session.post(
                UPI_CHECKOUT_CONFIRM_URL,
                json={"checkout_session_id": state.cs_id, "selected_payment_method_type": "upi"},
                timeout=CHATGPT_TIMEOUT,
            )
            confirm_json = {}
            if confirm_chatgpt.status_code < 400:
                confirm_json = confirm_chatgpt.json() or {}
            ops._upi_dump_http(
                confirm_chatgpt,
                "chatgpt_approve_confirm",
                {"checkout_session_id": state.cs_id, "selected_payment_method_type": "upi"},
                "POST",
                UPI_CHECKOUT_CONFIRM_URL,
                force=confirm_chatgpt.status_code >= 400,
            )
            if str(confirm_json.get("result", "")).lower() == "approved":
                state.emit("approve", "approved via confirm endpoint")
                state.approval_data = confirm_json
                state.approval_ok = True
            else:
                state.approval_data = confirm_json
        except Exception as exc:
            state.emit("approve", f"confirm endpoint error (non-fatal): {type(exc).__name__}: {exc}")

    return _approve_run_slices(
        ops,
        state,
        approve_session,
        cycle=cycle,
        cycles=cycles,
        per_cycle=per_cycle,
        attempt_no=attempt_no,
        blocked_count=blocked_count,
    )


def _stage_approve(ops: UpiOperations, state: UpiStageContext) -> Any:
    # ── Stage 6: ChatGPT approve ─────────────────────────────────────
    # 门禁严格对齐参考实现的三分支（参见参考 idx_extract 的三段 if/elif）：
    #   1) 已有 redirect              -> 不需要 approve，直接进 Stage 7
    #   2) 无 redirect 且 requires_approval -> 必须 approve
    #   3) 无 redirect 也无 QR        -> 只轮询 payment_pages 最终确认，不发 approve
    #   4) 无 redirect 但有 QR        -> 已拿到可用物，不必再 approve
    # 旧实现用的是「状态是 requires_approval 或 没有 redirect」这种并集，
    # 会把分支 3/4 也拖进 approve，既多发无谓请求也会阻塞在 60 次重试上。
    confirm_redirect = ops._upi_extract_redirect_url(state.confirm_data)
    confirm_qr_urls = ops._upi_extract_qr_candidates(state.confirm_data)
    submission = ops._upi_find_submission_attempt(state.confirm_data)
    submission_state = str(submission.get("state") or "")
    needs_approval = not confirm_redirect and submission_state == "requires_approval"
    needs_final_poll = not confirm_redirect and not confirm_qr_urls and submission_state != "requires_approval"
    if needs_final_poll:
        state.emit(
            "approve",
            "confirm 无 redirect/QR 且非 requires_approval，跳过 approve 直接做最终确认轮询",
        )
    state.approval_blocked = False
    # 注意：approval_ok / approval_data 必须在这里就绑定。
    # Stage 7 会无条件遍历 (confirm_data, approval_data)，若只在
    # needs_approval 分支里赋值，跳过 approve 时会 UnboundLocalError。
    state.approval_ok = False
    state.approval_data = {}
    if needs_approval:
        state.emit(
            "approve",
            f"Stage 6: ChatGPT approve using {ops.redact_proxy_text(state.approve_proxy or 'DIRECT', state.approve_proxy)}",
        )
        if state.browser_rail and not state.approval_ok:
            _approve_via_browser(ops, state)
        # ── P1-2：approve 分轮（cycle），每轮重建 session 并重签 Sentinel ────
        #
        # 旧实现用**同一个** session 打完全部尝试。``reference`` 形态下 approve
        # 复用 checkout 阶段的 SEN/SO 对，于是 blocked 之后调
        # ``_upi_apply_approve_risk`` 只是把同一份风控上下文原样重贴（该函数在
        # reference 形态下**不再 mint**），等于把同一个请求重放 N 次 —— 而本函数
        # 在 blocked 分支的注释里已经写明「只换 UA 而沿用同一份风控上下文……
        # 必然继续 blocked」，控制流却没有据此改变。参考实现
        # ``approve_with_retry``（upi_extract.py:6791）是按 cycles × per_cycle
        # 计划、每轮重建会话的。
        #
        # 默认 ``approve_cycles=1`` ⇒ 尝试总数仍是 ``max_approve_attempts``，
        # 与改动前逐条一致。唯一行为差异：reference 形态下 blocked 会提前结束
        # 本轮 —— 剩余尝试只会拿到同样的 blocked，只会白烧请求与审批窗口。
        cycles = max(1, _int_or(getattr(state, "approve_cycles", 1), 1))
        per_cycle = max(1, -(-state.max_approve_attempts // cycles))
        attempt_no = 0
        blocked_count = 0
        for cycle in range(1, cycles + 1):
            if state.approval_ok:
                break
            if cycle > 1:
                state.emit(
                    "approve",
                    f"cycle {cycle}/{cycles}: fresh session + fresh Sentinel for the same Checkout",
                )
            attempt_no, blocked_count = _approve_one_cycle(
                ops,
                state,
                cycle=cycle,
                cycles=cycles,
                per_cycle=per_cycle,
                attempt_no=attempt_no,
                blocked_count=blocked_count,
            )

        if not state.approval_ok:
            # 参考实现的判据：全部尝试都 blocked ⇒ 这是 provider 侧风控，
            # 不是「再等等就好」，必须让上层能区分出来。
            if blocked_count and blocked_count >= max(attempt_no, 1):
                state.approval_blocked = True
                state.emit(
                    "approve",
                    f"all {attempt_no} attempts blocked across {cycles} cycle(s) (provider risk control)",
                )
            else:
                state.emit("approve", "approval failed after all attempts, continuing to extraction")

    return None


_STAGES: tuple[Any, ...] = (
    _stage_checkout,
    _stage_stripe_init,
    _stage_free_trial,
    _stage_cpmt,
    _stage_oaics,
    _stage_tax_customer,
    _stage_repeat_tax,
    _stage_confirm,
    _stage_approve,
    _stage_mandate,
    _stage_redirect,
    _stage_verify,
)


def run_upi_qr_link_once(
    ops: UpiOperations,
    access_token: str,
    proxy: Any = None,
    auth_context: dict[str, Any] | None = None,
    checkout_proxy: str | None = None,
    provider_proxy: str | None = None,
    approve_proxy: str | None = None,
    target_country: str | None = None,
    checkout_country: str | None = None,
    payment_country: str | None = None,
    require_zero: bool | None = None,
    qr_path: str | None = None,
    runtime_config: Mapping[str, Any] | None = None,
    proxy_state: Any = None,
    device_id: str | None = None,
    session_token: str | None = None,
    wait_paid: bool = False,
    paid_timeout: float = 900.0,
    require_server_upi_mandate: bool = False,
    rotate_fingerprint: bool = False,
) -> dict[str, Any]:
    """Generate a UPI payment link with full Stripe Confirm + Approve flow.

    ``proxy_state`` 是可选的 ``PayPalProxyState``（或任何实现
    ``record_zero_result(proxy, country, amount)`` 的对象）。传入后，本轮
    checkout 的实付金额会被记进 0 元缓存，供后续批次做代理调度。
    **不传即完全关闭**，既有调用方行为不变。

    Implements the complete UPI extraction pipeline over the **custom checkout**
    protocol (2026-09-17 rewrite; was ``hosted``):

      1. ChatGPT checkout (create cs_id) -- ``checkout_ui_mode=custom``
      2. Stripe init (build ctx: guid/muid/sid, elements session, init_checksum)
      3. Free trial detection (coupon / discount / amount analysis)
      4. Tax region update (IN billing) + customer_data sync
      5. Stripe confirm (upi PM inline or by reference) with expected_amount +
         last_displayed_line_item_group_details
      6. ChatGPT approve (handle ``blocked`` by refreshing client ids)
      7. Poll payment_pages / setup_intent -> extract redirect / upi:// URI
         -> hydrate hosted instructions -> follow external redirect -> render QR

    Returns ``upi://`` deep link + QR PNG path on success, or the Stripe
    hosted instructions URL / hosted fallback if UPI data is not available.
    """
    state = UpiStageContext()
    state.access_token = access_token
    state.proxy = proxy
    state.auth_context = auth_context
    state.checkout_proxy = checkout_proxy
    state.provider_proxy = provider_proxy
    state.approve_proxy = approve_proxy
    state.target_country = target_country
    state.checkout_country = checkout_country
    state.payment_country = payment_country
    state.require_zero = require_zero
    state.qr_path = qr_path
    state.runtime_config = runtime_config
    state.proxy_state = proxy_state
    state.device_id = device_id
    state.session_token = session_token
    state.wait_paid = wait_paid
    state.paid_timeout = paid_timeout
    state.require_server_upi_mandate = require_server_upi_mandate
    state._rc = ops._resolve_upi_runtime(
        access_token=state.access_token,
        proxy=state.proxy,
        checkout_proxy=state.checkout_proxy,
        provider_proxy=state.provider_proxy,
        approve_proxy=state.approve_proxy,
        target_country=state.target_country,
        checkout_country=state.checkout_country,
        payment_country=state.payment_country,
        require_zero=state.require_zero,
        runtime_config=state.runtime_config,
        device_id=state.device_id,
        session_token=state.session_token,
        auth_context=state.auth_context,
        rotate_fingerprint=rotate_fingerprint,
    )
    cfg = state._rc.cfg
    state.upi_cfg = state._rc.upi_cfg
    stage_proxies = state._rc.stage_proxies
    state.checkout_proxy = str(state._rc.checkout_proxy or "")
    state.provider_proxy = str(state._rc.provider_proxy or "")
    state.approve_proxy = str(state._rc.approve_proxy or "")
    regions = state._rc.regions
    state.checkout_country = str(state._rc.checkout_country or "")
    state.payment_country = str(state._rc.payment_country or "")
    state.target_country = str(state._rc.target_country or "")
    state.currency = state._rc.currency
    state.payment_currency = state._rc.payment_currency
    state.require_zero = state._rc.require_zero
    state.checkout_ui_mode = state._rc.checkout_ui_mode
    state.inline_pm = state._rc.inline_pm
    state.approve_shape = state._rc.approve_shape
    state.payment_method_selection_flow = state._rc.payment_method_selection_flow
    state.update_tax_region = state._rc.update_tax_region
    state.update_customer_data = state._rc.update_customer_data
    state.max_approve_attempts = state._rc.max_approve_attempts
    state.approve_cycles = state._rc.approve_cycles
    state.poll_max_attempts = state._rc.poll_max_attempts
    state.approve_backoff_cap = state._rc.approve_backoff_cap
    state.local_mandate_enabled = state._rc.local_mandate_enabled
    state.browser_rail = state._rc.browser_rail
    fingerprint_index = state._rc.fingerprint_index
    state.fingerprint = state._rc.fingerprint
    state.billing = state._rc.billing
    state.device_id = str(state._rc.device_id or "")
    state.session_token = str(state._rc.session_token or "")
    state.cookie_header = str(state._rc.cookie_header or "")
    state.account_id = str(state._rc.account_id or "")
    state.account_key = str(getattr(state._rc, "account_key", "") or "")

    state.emit = ops._emit
    _out = _stage_pre_exit(ops, state)
    if _out is not None:
        return _out
    try:
        for _stage in _STAGES:
            _out = _stage(ops, state)
            if _out is not None:
                return _out
    except Exception as e:
        # 把失败原因压成可判读的 error_code。历史实现一律返回
        # "upi_qr_failed"，调用方只能读 error 字符串做子串匹配——
        # 而 error_classification 又不认识 generic_decline / approve blocked
        # 这些 UPI 专有说法（实测都落到 "unknown"）。
        # 这里就地给出稳定代码，让上层不必解析自然语言。
        return {
            "ok": False,
            "error": str(e),
            "error_code": ops._upi_classify_failure(e),
            "payment_method": "upi",
            "url": "",
            "qr_path": "",
        }
    return {}
