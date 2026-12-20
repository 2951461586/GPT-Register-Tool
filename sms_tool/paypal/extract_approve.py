"""PayPal PPLinkExtractor stage functions (split out of ``paypal/extract.py``)."""

from __future__ import annotations

from ..payment.wire import CheckoutApprovalBlockedError
from ..payment.wire import PayPalHttpError
from ..payment.wire import PaymentOutcomeUnknownError
import contextlib
import time

from ..kernel.timeouts import CHATGPT_TIMEOUT
from ..payment.pp_link_helpers import (
    STRIPE_VERSION,
    DEFAULT_TIMEOUT,
    extract_redirect_url,
)


from .proxy import (
    redact_proxy_url,
)

from ..transport import endpoints


def chatgpt_approve(ext, cs_id: str, processor_entity: str):
    ext._active_stage = "approve"
    ext._log("approve", f"Stage 3: proxy={redact_proxy_url(ext.approve_proxy)} ChatGPT approve")
    cs = ext._approve_session()
    cs.headers.update(
        {
            "Referer": endpoints.chatgpt_checkout_page(processor_entity, cs_id),
        }
    )
    sentinel_headers = ext._fresh_approval_sentinel(cs)
    # sentinel ping
    with contextlib.suppress(Exception):
        cs.post(
            endpoints.CHATGPT_SENTINEL_PING,
            json={},
            headers={
                **sentinel_headers,
                "x-openai-target-path": "/backend-api/sentinel/ping",
                "x-openai-target-route": "/backend-api/sentinel/ping",
            },
            timeout=CHATGPT_TIMEOUT,
        )
    endpoint = endpoints.CHATGPT_CHECKOUT_APPROVE
    approval_headers = {
        **sentinel_headers,
        "x-openai-target-path": "/backend-api/payments/checkout/approve",
        "x-openai-target-route": "/backend-api/payments/checkout/approve",
    }
    try:
        r = cs.post(
            endpoint,
            json={"checkout_session_id": cs_id, "processor_entity": processor_entity},
            headers=approval_headers,
            timeout=CHATGPT_TIMEOUT,
        )
    except TypeError as exc:
        # Small injected transports used by integrations may not expose a
        # per-request headers parameter. Preserve the same session-bound
        # headers without weakening production requests.
        if "headers" not in str(exc):
            raise
        cs.headers.update(approval_headers)
        r = cs.post(
            endpoint,
            json={"checkout_session_id": cs_id, "processor_entity": processor_entity},
            timeout=CHATGPT_TIMEOUT,
        )
    if r.status_code == 409:
        payload = {}
        with contextlib.suppress(Exception):
            payload = r.json() or {}
        if (
            str(payload.get("result") or "").strip().lower() == "blocked"
            or "blocked" in str(getattr(r, "text", "") or "").lower()
        ):
            raise CheckoutApprovalBlockedError(endpoint, r)
    if r.status_code >= 400:
        raise PayPalHttpError(
            "approve",
            endpoint,
            r,
            retryable=r.status_code in {408, 425, 429} or r.status_code >= 500,
        )
    result = (r.json() or {}).get("result")
    if str(result or "").strip().lower() == "blocked":
        raise CheckoutApprovalBlockedError(endpoint, r)
    if result != "approved":
        raise PayPalHttpError("approve", endpoint, r, retryable=False)
    ext._log("approve", "ChatGPT approve 成功")


def poll_payment_page(ext, cs_id: str, timeout_seconds: float = 45) -> str:
    """轮询 Stripe payment page 获取 redirect URL。"""
    ext._log("poll", f"轮询 payment page (超时 {timeout_seconds}s)")
    stripe = getattr(ext, "_stripe_session", None) or ext._set_stripe_proxy(ext.provider_proxy)
    deadline = time.time() + timeout_seconds
    params = {
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[session_id]": ext.elements_session_id,
        "elements_session_client[stripe_js_id]": ext.stripe_js_id,
        "elements_session_client[locale]": "en",
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_options_client[saved_payment_method][enable_save]": "never",
        "elements_options_client[saved_payment_method][enable_redisplay]": "never",
        "key": ext.stripe_pk,
        "_stripe_version": STRIPE_VERSION,
    }
    poll_count = 0
    while time.time() < deadline:
        poll_count += 1
        r = stripe.get(f"{endpoints.STRIPE_PAYMENT_PAGES}/{cs_id}", params=params, timeout=DEFAULT_TIMEOUT)
        if r.status_code == 200:
            payload = r.json() or {}
            url = extract_redirect_url(payload)
            if url:
                ext._log("poll", f"第 {poll_count} 次轮询发现 redirect URL")
                return url
            # 检查 submission 状态
            submission = payload.get("submission_attempt") or {}
            if isinstance(submission, dict):
                state = submission.get("state")
                if state == "requires_approval":
                    raise Exception("requires_approval")
                if state == "failed":
                    raise Exception(f"submission failed: {submission}")
        if poll_count % 5 == 0:
            ext._log("poll", f"第 {poll_count} 次轮询...")
        time.sleep(1)
    raise Exception(f"轮询超时 ({timeout_seconds}s)")


def prepare_approve_proxy(ext) -> None:
    """Resolve the approve egress before any side effect is issued.

    Proxy preparation is the only part of Stage 3 that runs before the
    approve POST, so it is the only part that may be retried with a fresh
    session.
    """
    base_proxy = ext.approve_proxy
    for attempt in range(1, ext.max_stage_retries + 1):
        try:
            ext.approve_proxy = ext._prepare_stage_proxy("approve", base_proxy, attempt)
            return
        except Exception as exc:
            ext._record_stage_result("approve", ext.approve_proxy, False, str(exc))
            ext._log("approve", f"approve 代理第 {attempt} 次准备失败: {exc}")
            if attempt >= ext.max_stage_retries:
                raise


def approve_and_poll(ext, cs_id: str, processor_entity: str) -> str:
    """Approve once, then poll for the provider redirect URL.

    This never re-drives approval on the same Checkout. An explicit
    ``blocked`` response is a known rejection and is handled by rebuilding
    the complete workflow; ambiguous failures remain reconciliation cases.
    """
    ext._prepare_approve_proxy()
    try:
        ext._chatgpt_approve(cs_id, processor_entity)
    except CheckoutApprovalBlockedError:
        raise
    except Exception as exc:
        ext._record_stage_result("approve", ext.approve_proxy, False, str(exc))
        ext._log("approve", f"approve 失败，不重试以避免重复授权: {exc}")
        raise PaymentOutcomeUnknownError(
            f"approve_outcome_unknown: {exc}",
            stage="approve",
            error_code="approve_outcome_unknown",
        ) from exc
    if ext.enable_promotion:
        ext.promotion_applied = ext.checkout_update_promotion(cs_id, processor_entity)
        if ext.promotion_applied and ext.promotion_taxes:
            ext._checkout_update_taxes(cs_id, processor_entity)
        if ext.require_zero:
            ext._stripe_init(cs_id, enforce_zero=True)
    try:
        redirect_url = ext._poll_payment_page(cs_id, timeout_seconds=45)
    except Exception as exc:
        ext._record_stage_result("approve", ext.approve_proxy, False, str(exc))
        ext._log("poll", f"approve 已提交但轮询未取到 redirect，不重发 approve: {exc}")
        raise PaymentOutcomeUnknownError(
            f"approve_submitted_poll_incomplete: {exc}",
            stage="poll",
            error_code="approve_poll_outcome_unknown",
        ) from exc
    ext._record_stage_result("approve", ext.approve_proxy, True)
    return redirect_url
