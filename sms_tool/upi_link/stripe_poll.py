"""Payment-page summary and poll loop extracted from `stripe.py`."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from typing import Any
from ..payment.pp_link_helpers import DEFAULT_TIMEOUT, STRIPE_VERSION
import json
import time
from ._extract import (
    _upi_extract_qr_candidates,
    _upi_extract_redirect_url,
    _upi_find_submission_attempt,
    _upi_first_value_by_key,
    _upi_is_provider_decline_text,
    _upi_provider_decline_message,
    _upi_raise_if_setup_intent_blocked,
    _upi_setup_intent_last_error,
)
from .constants import (
    STRIPE_INTENT_URL_T,
    STRIPE_PAYMENT_PAGE_GET_URL_T,
    UPI_DECLINE_PM_RETRIES,
    UPI_SECOND_CONFIRM_MARKERS,
)
from .env import _emit, _env_bool, _env_int
from .dump import _upi_dump_http
from .stripe_payloads import _upi_elements_session_params


def _upi_payment_page_summary(payload: Any) -> dict[str, Any]:
    """参考实现 ``payment_page_summary``: 轮询可观测性的结构化摘要。"""
    if not isinstance(payload, dict):
        return {}
    _raw_elements_options: object = payload.get("elements_options")
    elements_options: dict = _raw_elements_options if isinstance(_raw_elements_options, dict) else {}
    submission = _upi_find_submission_attempt(payload)
    next_action = _upi_first_value_by_key(payload, "next_action")
    payment_intent = _upi_first_value_by_key(payload, "payment_intent")
    setup_intent = _upi_first_value_by_key(payload, "setup_intent")
    summary: dict[str, Any] = {
        "object": payload.get("object"),
        "id": payload.get("id"),
        "status": payload.get("status"),
        "payment_status": payload.get("payment_status"),
        "amount": elements_options.get("amount") if elements_options else _upi_first_value_by_key(payload, "amount"),
        "currency": payload.get("currency") or (elements_options.get("currency") if elements_options else None),
        "mode": elements_options.get("mode") if elements_options else payload.get("mode"),
        "payment_method_types": elements_options.get("payment_method_types") if elements_options else None,
        "submission_state": submission.get("state") if submission else None,
        "submission_status": submission.get("status") if submission else None,
        "has_next_action": isinstance(next_action, dict) and bool(next_action),
    }
    if isinstance(payment_intent, dict):
        summary["payment_intent_status"] = payment_intent.get("status")
    elif isinstance(payment_intent, str):
        summary["payment_intent"] = payment_intent
    if isinstance(setup_intent, dict):
        summary["setup_intent_status"] = setup_intent.get("status")
    elif isinstance(setup_intent, str):
        summary["setup_intent"] = setup_intent
    return {key: value for key, value in summary.items() if value not in (None, "", [], {})}


def _upi_format_summary(summary: Mapping[str, Any]) -> str:
    return ", ".join(f"{key}={value}" for key, value in summary.items())


def _upi_intent_redirect_url(
    stripe: Any,
    intent_payload: Any,
    stripe_pk: str,
    current_pm_id: str = "",
) -> str:
    """参考实现 ``stripe_intent_redirect_url``: 从 setup/payment intent 取跳转。"""
    if not isinstance(intent_payload, dict):
        return ""
    intent_id = str(intent_payload.get("id") or "").strip()
    client_secret = str(intent_payload.get("client_secret") or "").strip()
    if not intent_id or not client_secret:
        return ""
    intent_object = str(intent_payload.get("object") or "").strip()
    intent_path = (
        "setup_intents" if intent_object == "setup_intent" or intent_id.startswith("seti_") else "payment_intents"
    )
    params = {"key": stripe_pk, "client_secret": client_secret}
    url = STRIPE_INTENT_URL_T.format(intent_path=intent_path, intent_id=intent_id)
    try:
        resp = stripe.get(url, params=params, timeout=DEFAULT_TIMEOUT)
    except Exception as exc:
        _emit("intent", f"intent lookup failed (non-fatal): {type(exc).__name__}: {exc}")
        return ""
    if resp.status_code != 200:
        _emit("intent", f"intent lookup returned HTTP {resp.status_code} (non-fatal)")
        _upi_dump_http(resp, "intent_lookup_error", None, "GET", url, force=resp.status_code >= 400)
        return ""
    try:
        payload = resp.json() or {}
    except (ValueError, TypeError) as exc:
        # 不能静默：JSON 解析失败会让下面的 last_setup_error 判读拿到空 payload，
        # 于是「风控已拒绝」被误判成「还在等待」。这里把原文留进 payload 也留进日志。
        _emit("intent", f"intent JSON parse failed (non-fatal): {type(exc).__name__}: {exc}")
        payload = {"_raw_text": getattr(resp, "text", "")}
    _upi_raise_if_setup_intent_blocked(payload, "stripe intent", current_pm_id=current_pm_id)
    return _upi_extract_redirect_url(payload)


def _upi_payload_intent_redirect_url(
    stripe: Any,
    payload: Any,
    stripe_pk: str,
    current_pm_id: str = "",
) -> str:
    """参考实现 ``stripe_payload_intent_redirect_url``: 遍历 payload 里的 intent。"""
    if not isinstance(payload, dict):
        return ""
    for intent_key in ("setup_intent", "payment_intent"):
        candidates: list[Any] = []
        direct = payload.get(intent_key)
        if isinstance(direct, dict):
            candidates.append(direct)
        nested = _upi_first_value_by_key(payload, intent_key)
        if isinstance(nested, dict) and all(nested is not item for item in candidates):
            candidates.append(nested)
        for intent_payload in candidates:
            redirect_url = _upi_intent_redirect_url(stripe, intent_payload, stripe_pk, current_pm_id=current_pm_id)
            if redirect_url:
                return redirect_url
    return ""


def _upi_needs_setup_recover(payload: Any) -> bool:
    """参考实现 ``need_setup_recover``（``provider_checkout``）的判据。

    批准之后的 Payment Page 常常给出「已批准但没有任何 redirect/QR」的形态，
    SetupIntent 停在 ``requires_payment_method``。UPI AutoPay 只有直连
    SetupIntent 补交 mandate 才会产出 ``upi://``。缺这道判据时，下面的
    ``failed`` 分支会把同一个 ``generic_decline`` 误判成终态拒绝（2026-09-30
    实测：approve 第 1 次就 approved，然后立刻死在这里，只拿到 hosted 兜底）。

    条件与参考实现逐条对齐：无 redirect/QR，且
    ``setup_status in {requires_payment_method, requires_confirmation, ""}``
    或存在 setup_intent 失败原因或命中 ``generic_decline``。
    """
    if not isinstance(payload, Mapping):
        return False
    if _upi_extract_redirect_url(payload) or _upi_extract_qr_candidates(payload):
        return False
    setup_intent = _upi_first_value_by_key(payload, "setup_intent")
    status = str(setup_intent.get("status") or "").lower() if isinstance(setup_intent, Mapping) else ""
    if status in ("requires_payment_method", "requires_confirmation", ""):
        return True
    failure = _upi_setup_intent_last_error(payload)
    return bool(failure)


def _upi_poll_payment_page(
    stripe: Any,
    cs_id: str,
    stripe_pk: str,
    ctx: Mapping[str, Any],
    current_pm_id: str = "",
    rescue: Callable[[Mapping[str, Any]], bool] | None = None,
    recover_decline: Callable[[Mapping[str, Any]], str] | None = None,
    max_attempts: int | None = None,
) -> tuple[str, list[str]]:
    """参考实现 ``poll_payment_page``: 轮询到「真跳转 / QR」或终态。

    返回 ``(redirect_url, qr_candidates)``。与旧实现的关键差异:

    * 识别终态 ``requires_approval``（继续等）与 ``failed``（含 generic_decline →
      直接判风控拒绝, 不再空转）。
    * 每轮都判读 SetupIntent 的 ``last_setup_error``。
    * 拿到 ``next_action`` 但没有直接可用的 URL 时, 还会追问 intent 一次。

    ``rescue`` 是批准后「SetupIntent 未产出动作」的补交回调（参考实现
    ``need_setup_recover`` + ``confirm_local_setup_intent``，见
    :func:`_upi_needs_setup_recover`）。只在第一轮命中时调一次；返回 ``True``
    表示确实补交了，值得再轮询一轮。策略留在调用方，这里只管循环控制。

    ``recover_decline`` 是 ``generic_decline`` 的重试回调：它返回**新的**
    ``pm_`` id 表示已经换支付方式并重新提交，循环拿新 id 继续轮询（``current_pm_id``
    同步更新，否则 :func:`_upi_setup_intent_last_error` 的残留错误过滤会失配）；
    返回空串则按原来的终态处理。``generic_decline`` 在 Stripe 口径下是可重试的
    支付方式级失败，不是 session 死亡，详见 :data:`UPI_DECLINE_PM_RETRIES`。

    ``max_attempts`` bounds the number of rounds; ``None`` keeps the pure
    wall-clock behavior (``UPI_POLL_TIMEOUT``). This is the single owner of the
    poll budget, so the caller passes ``poll_max_attempts`` here instead of
    wrapping this function in an outer loop.
    """
    deadline = time.time() + _env_int("UPI_POLL_TIMEOUT", 45)
    params = {
        **_upi_elements_session_params(ctx),
        "key": stripe_pk,
        "_stripe_version": STRIPE_VERSION,
    }
    url = STRIPE_PAYMENT_PAGE_GET_URL_T.format(cs_id=cs_id)
    last_error = ""
    last_summary = ""
    grace_deadline = 0.0
    grace_seconds = _env_int("UPI_FAILED_STATE_GRACE_POLL", 5, minimum=1)
    attempted_rescue = False
    # ``generic_decline`` 是支付方式级可重试失败（见 UPI_DECLINE_PM_RETRIES）。
    decline_retry_limit = _env_int("UPI_DECLINE_PM_RETRIES", UPI_DECLINE_PM_RETRIES, minimum=0)
    decline_retries = 0
    attempts = 0

    while time.time() < deadline and (max_attempts is None or attempts < max_attempts):
        attempts += 1
        try:
            resp = stripe.get(url, params=params, timeout=DEFAULT_TIMEOUT)
        except Exception as exc:
            last_error = f"poll transport error: {type(exc).__name__}"
            time.sleep(1)
            continue
        if resp.status_code >= 400:
            last_error = f"HTTP {resp.status_code}"
            _upi_dump_http(resp, "poll_error", None, "GET", url, force=True)
            if _env_bool("UPI_STOP_ON_POLL_4XX", False):
                break
            time.sleep(1)
            continue
        try:
            payload = resp.json() or {}
        except (ValueError, TypeError) as exc:
            # 静默置空会让本轮 summary 为空、状态判读跳过——看起来「没有进展」，
            # 实际是解析失败。留一行诊断，失败现场也能对着 dump 复盘。
            payload = {}
            _emit("poll", f"payment_page JSON parse failed: {type(exc).__name__}: {exc}")
        summary = _upi_payment_page_summary(payload)
        summary_text = _upi_format_summary(summary) if summary else ""
        if summary_text and summary_text != last_summary:
            last_summary = summary_text
            _emit("poll", f"summary: {summary_text}")

        redirect_url = _upi_extract_redirect_url(payload)
        qr_urls = _upi_extract_qr_candidates(payload)
        if redirect_url or qr_urls:
            _upi_dump_http(resp, "poll_success", params, "GET", url, force=True)
            return redirect_url, qr_urls

        # 批准后没有任何 redirect/QR 时先补交 SetupIntent，再判失败。
        if not attempted_rescue and rescue is not None and _upi_needs_setup_recover(payload):
            attempted_rescue = True
            if rescue(payload):
                last_error = "post-approval SetupIntent rescue attempted"
                time.sleep(1)
                continue

        submission = _upi_find_submission_attempt(payload)
        state = str(submission.get("state") or "")
        if state == "requires_approval":
            last_error = "payment_pages still requires_approval"
            time.sleep(1)
            continue
        if state == "failed":
            last_message = json.dumps(submission.get("last_error") or {}, ensure_ascii=False)
            declined = _upi_is_provider_decline_text(last_message) or _upi_is_provider_decline_text(
                _upi_setup_intent_last_error(payload, current_pm_id)
            )
            if declined:
                if not grace_deadline:
                    grace_deadline = time.time() + grace_seconds
                    _emit("poll", f"observed failed/generic_decline, grace poll {grace_seconds}s")
                if time.time() < grace_deadline:
                    last_error = "failed generic_decline grace polling"
                    time.sleep(1)
                    continue
                # 换一个全新 pm_ 再 confirm 同一个 cs_id —— Stripe 口径下拒的是
                # 这一次支付方式，而不是这个 session；直接判死会丢掉可重试的机会。
                if decline_retries < decline_retry_limit and recover_decline is not None:
                    decline_retries += 1
                    _emit(
                        "poll",
                        f"generic_decline is payment-method level; "
                        f"swapping in a fresh one ({decline_retries}/{decline_retry_limit})",
                    )
                    replacement = str(recover_decline(payload) or "")
                    if replacement:
                        current_pm_id = replacement
                        grace_deadline = 0.0
                        last_error = f"fresh payment method {replacement} submitted"
                        time.sleep(1)
                        continue
                raise RuntimeError(_upi_provider_decline_message("stripe payment_pages"))
            raise RuntimeError(f"Stripe submission failed: {submission}")

        _upi_raise_if_setup_intent_blocked(payload, "stripe payment_pages", current_pm_id=current_pm_id)
        intent_redirect = _upi_payload_intent_redirect_url(stripe, payload, stripe_pk, current_pm_id=current_pm_id)
        if intent_redirect:
            return intent_redirect, qr_urls
        last_error = str(summary_text or "waiting")
        time.sleep(1)

    raise RuntimeError(f"redirect url resolution timeout: {last_error}")


def _upi_should_retry_second_confirm(error: Any) -> bool:
    text = str(error or "").lower()
    return any(marker in text for marker in UPI_SECOND_CONFIRM_MARKERS)
