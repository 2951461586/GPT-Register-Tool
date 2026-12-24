from __future__ import annotations
from ..transport import endpoints

from ..payment.pp_link_helpers import DEFAULT_TIMEOUT, STRIPE_VERSION
from typing import Any
from collections.abc import Mapping
from collections.abc import Sequence
import json
from ._extract import (
    _upi_int_value,
)
from .constants import (
    STRIPE_PAYMENT_METHODS_URL,
    STRIPE_PAYMENT_PAGE_INIT_URL_T,
    UPI_FINGERPRINT_TEMPLATES,
    UPI_LOCAL_MANDATE_STRIPE_VERSION,
    UPI_STRIPE_FINGERPRINT_TAGS,
    UPI_STRIPE_FINGERPRINT_URL,
)
from .env import _emit, _env_str
from .dump import _upi_dump_http
from .session import _normalize_hosted_checkout_url, _upi_apply_fingerprint, _write_qr_png


from .stripe_payloads import (
    _upi_elements_session_params as _upi_elements_session_params,
    _upi_build_init_body as _upi_build_init_body,
    _upi_passive_captcha_config as _upi_passive_captcha_config,
    _upi_passive_captcha_fields as _upi_passive_captcha_fields,
    _upi_apply_passive_captcha as _upi_apply_passive_captcha,
    _build_reference_confirm_body as _build_reference_confirm_body,
    _confirm_inline_pm_fields as _confirm_inline_pm_fields,
    _upi_build_confirm_body as _upi_build_confirm_body,
    _upi_build_ctx as _upi_build_ctx,
    _upi_rebuild_ctx as _upi_rebuild_ctx,
    _upi_build_confirmation_token_body as _upi_build_confirmation_token_body,
)
from .stripe_poll import (
    _upi_payment_page_summary as _upi_payment_page_summary,
    _upi_format_summary as _upi_format_summary,
    _upi_intent_redirect_url as _upi_intent_redirect_url,
    _upi_payload_intent_redirect_url as _upi_payload_intent_redirect_url,
    _upi_needs_setup_recover as _upi_needs_setup_recover,
    _upi_poll_payment_page as _upi_poll_payment_page,
    _upi_should_retry_second_confirm as _upi_should_retry_second_confirm,
)
from .stripe_mandate import (
    _upi_local_mandate_amount as _upi_local_mandate_amount,
    _upi_local_mandate_variants as _upi_local_mandate_variants,
    _upi_flatten_stripe_params as _upi_flatten_stripe_params,
    _upi_confirm_local_mandate as _upi_confirm_local_mandate,
)


def _upi_register_stripe_fingerprint(
    stripe: Any,
    stripe_js_id: str,
    fingerprint: Mapping[str, str],
    tags: Sequence[str] = UPI_STRIPE_FINGERPRINT_TAGS,
) -> list[int]:
    """向 ``m.stripe.com/6`` 登记设备指纹（Stripe.js 的业务请求前置调用）。

    真实浏览器在任何业务请求之前先发这几次 POST；文档明确说**不发也能支付成功**，
    但「长期使用同一个 guid/muid 而从未注册过指纹」是 Stripe Radar 能直接看出来的
    异常。只登记我们**确实在做**的两个生命周期事件，不伪造 adyen /
    payment-element 挂载（我们没有挂载 Elements）。

    纯 best-effort：任何异常都吞掉，只把 HTTP 状态码回给调用方做诊断。
    """
    analytics = json.dumps(
        {
            "ua": str(fingerprint.get("user_agent") or ""),
            "locale": str(fingerprint.get("locale") or ""),
            "timezone": str(fingerprint.get("timezone") or ""),
            "platform": str(fingerprint.get("sec_ch_ua_platform") or ""),
            "accept_language": str(fingerprint.get("accept_language") or ""),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    statuses: list[int] = []
    for tag in tags:
        try:
            resp = stripe.post(
                UPI_STRIPE_FINGERPRINT_URL,
                data={"v2": "1", "id": stripe_js_id, "tag": tag, "src": "js", "a": analytics},
                timeout=DEFAULT_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 - 指纹登记不能阻断主流程
            _emit("fingerprint", f"m.stripe.com/6 {tag} transport error: {type(exc).__name__}: {str(exc)[:120]}")
            statuses.append(-1)
            continue
        status, _ = _upi_int_value(getattr(resp, "status_code", 0))
        statuses.append(status)
    _emit("fingerprint", f"m.stripe.com/6 registered: {statuses}")
    return statuses


#: ``_upi_build_ctx`` 每次返回全新 dict，而税区更新 / re-init 都要在拿到新 init 后
#: 重建一次 ctx。这几个键是**已经付过代价**才拿到的，重建时必须带过去：
#:
#: * ``passive_captcha`` 丢掉 ⇒ Stage 5 的 confirm 缺 ``passive_captcha_token``，
#:   Stripe 回 ``generic_decline``（一轮 120s 求解白花 —— 2026-09-30 实测：solver
#:   报 token 就绪 len=4136，但 confirm 体里两个字段都没有）。
#: * ``guid`` / ``muid`` / ``sid`` 丢掉 ⇒ 同一个 session 里换了一套 Stripe.js
#:   身份三元组，指纹自相矛盾。
_UPI_CTX_CARRY_KEYS: tuple[str, ...] = ("passive_captcha", "guid", "muid", "sid")


def _upi_degraded_template() -> dict[str, str]:
    """降级指纹模板：chrome124 + macOS UA。

    参考实现把它用作 **VN 优惠阶段的常态身份**
    （``UPI_PROMOTION_IMPERSONATE=chrome124 # VN 优惠阶段避免 chrome136 403``）——
    也就是说，chrome136 会在该阶段被上游 WAF 判 403，而 chrome124 不会。

    本项目没有独立的 promote 阶段，所以把它改为**按需降级**：一旦观察到 403，
    就换到这套身份重试一次。降级模板按名字查找而不是硬取下标 ``[1]``——
    模板顺序调整时取下标会静默换错身份。
    """
    override = _env_str("UPI_DEGRADED_FINGERPRINT", "").strip()
    wanted = override or "chrome-mac"
    for template in UPI_FINGERPRINT_TEMPLATES:
        if template.get("name") == wanted:
            return dict(template)
    return dict(UPI_FINGERPRINT_TEMPLATES[0])


def _upi_is_403(response: Any) -> bool:
    """判定响应是否为 403（含 ``cf-mitigated`` 这类 WAF 标记）。"""
    if response is None:
        return False
    if getattr(response, "status_code", None) == 403:
        return True
    headers = getattr(response, "headers", None) or {}
    try:
        mitigated = str(headers.get("cf-mitigated") or "").strip().lower()
    except (AttributeError, TypeError):
        mitigated = ""
    return mitigated == "challenge"


def _upi_post_with_degrade(
    session: Any,
    url: str,
    *,
    data: Any = None,
    json_body: Any = None,
    fingerprint: Mapping[str, str] | None = None,
    stage: str = "stripe",
    timeout: float | None = None,
) -> tuple[Any, Mapping[str, str]]:
    """POST 一次；遇 403 就换降级指纹**重试一次**，返回 ``(响应, 最终指纹)``。

    为什么只重试一次：403 是身份被拒，换身份有明确因果；但如果新身份也被拒，
    继续换就是烧配额。上限 1 次既能覆盖「chrome136 → chrome124」这条已知的
    降级路径，又不会把失败放大成无限循环。

    重试前会**注销 session 上旧的指纹 header 再写新的**——``headers.update``
    只覆盖同名键，UA 变了而 ``sec-ch-ua-platform`` 没跟上就会造出更矛盾的指纹。
    """
    kwargs: dict[str, Any] = {"timeout": timeout if timeout is not None else DEFAULT_TIMEOUT}
    if data is not None:
        kwargs["data"] = data
    if json_body is not None:
        kwargs["json"] = json_body

    current = dict(fingerprint or {})
    resp = session.post(url, **kwargs)
    _upi_dump_http(resp, stage, data if data is not None else json_body, "POST", url, force=resp.status_code >= 400)
    if not _upi_is_403(resp):
        return resp, current

    degraded = _upi_degraded_template()
    if degraded.get("name") == current.get("name"):
        # 已经在用降级身份，再换就是同一套，没有意义
        _emit(stage, "403 with degraded fingerprint, not retrying (already degraded)")
        return resp, current

    _emit(stage, f"403 detected, retrying once with degraded fingerprint {degraded.get('name')}")
    _upi_apply_fingerprint(session, degraded)
    resp_retry = session.post(url, **kwargs)
    _upi_dump_http(
        resp_retry,
        f"{stage}_degraded",
        data if data is not None else json_body,
        "POST",
        url,
        force=resp_retry.status_code >= 400,
    )
    return resp_retry, degraded


def _upi_stripe_init(
    stripe: Any,
    cs_id: str,
    stripe_pk: str,
    fingerprint: Mapping[str, str],
    stripe_js_id: str,
) -> dict[str, Any]:
    """Stripe init（custom 模式）。返回 payload 并附带客户端上下文。

    403 时走一次指纹降级重试（``_upi_post_with_degrade``）；拿到的身份写回
    ``client_fingerprint_used``，让调用方后续阶段沿用同一套身份。
    """
    body = _upi_build_init_body(stripe_pk, fingerprint, stripe_js_id)
    init_url = STRIPE_PAYMENT_PAGE_INIT_URL_T.format(cs_id=cs_id)
    resp, used = _upi_post_with_degrade(
        stripe,
        init_url,
        data=body,
        fingerprint=fingerprint,
        stage="stripe_init",
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"stripe init failed: {resp.status_code} {str(getattr(resp, 'text', ''))[:300]}")
    payload = resp.json() or {}
    if not isinstance(payload, dict):
        payload = {}
    payload["client_stripe_js_id"] = stripe_js_id
    payload["client_fingerprint_used"] = dict(used)
    return payload


def _upi_create_upi_pm(
    stripe: Any,
    cs_id: str,
    stripe_pk: str,
    billing: Mapping[str, str],
) -> str:
    """参考实现 ``stripe_create_upi_pm``: 先建 PM, 再让 confirm 引用。"""
    body: dict[str, str] = {
        "billing_details[name]": str(billing.get("name") or ""),
        "billing_details[email]": str(billing.get("email") or ""),
        "billing_details[address][country]": str(billing.get("country") or "IN"),
        "billing_details[address][line1]": str(billing.get("line1") or ""),
        "billing_details[address][city]": str(billing.get("city") or ""),
        "billing_details[address][postal_code]": str(billing.get("postal_code") or ""),
        "type": "upi",
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "key": stripe_pk,
    }
    if billing.get("state"):
        body["billing_details[address][state]"] = str(billing["state"])
    if billing.get("line2"):
        body["billing_details[address][line2]"] = str(billing["line2"])
    resp = stripe.post(STRIPE_PAYMENT_METHODS_URL, data=body, timeout=DEFAULT_TIMEOUT)
    _upi_dump_http(
        resp,
        "stripe_create_pm",
        body,
        "POST",
        STRIPE_PAYMENT_METHODS_URL,
        force=resp.status_code >= 400,
    )
    if resp.status_code >= 400:
        raise RuntimeError(
            f"create UPI payment method failed: {resp.status_code} {str(getattr(resp, 'text', ''))[:400]}"
        )
    pm_id = str((resp.json() or {}).get("id") or "")
    if not pm_id.startswith("pm_"):
        raise RuntimeError(f"create UPI payment method returned bad payload: {str(getattr(resp, 'text', ''))[:300]}")
    return pm_id


_UPI_LOCAL_MANDATE_VERSIONS: tuple[str, ...] = (
    UPI_LOCAL_MANDATE_STRIPE_VERSION,
    f"{UPI_LOCAL_MANDATE_STRIPE_VERSION}; checkout_server_update_beta=v1; checkout_manual_approval_preview=v1",
    STRIPE_VERSION,
)


def _upi_hosted_fallback_result(
    *,
    cs_id: str,
    processor_entity: str,
    init: Mapping[str, Any],
    amount: int,
    payment_currency: str,
    target_country: str,
    checkout_country: str,
    payment_country: str,
    pm_types: list[str],
    checkout_proxy: str,
    provider_proxy: str,
    approve_proxy: str,
    checkout_ui_mode: str,
    qr_path: str | None,
    warning: str = "",
) -> dict[str, Any]:
    """confirm 失败时的 hosted 兜底结果（保持旧字段集, 只多增不减少）。"""
    hosted_url = _normalize_hosted_checkout_url(str(init.get("stripe_hosted_url") or ""))
    if not hosted_url:
        hosted_url = f"{endpoints.OPENAI_PAY_BASE}/c/pay/{cs_id}"
    written_qr_path = _write_qr_png(hosted_url, qr_path or "")
    result: dict[str, Any] = {
        "ok": True,
        "payment_method": "upi",
        "method": "upi",
        "link_type": "upi_hosted_fallback",
        "url": hosted_url,
        "qr_data": hosted_url,
        "qr_path": written_qr_path,
        "cs_id": cs_id,
        "processor_entity": processor_entity,
        "amount": amount,
        "currency": payment_currency.upper(),
        "target_country": target_country,
        "checkout_country": checkout_country,
        "billing_country": checkout_country,
        "payment_country": payment_country,
        "payment_method_types": pm_types,
        "checkout_proxy": checkout_proxy,
        "provider_proxy": provider_proxy,
        "approve_proxy": approve_proxy,
        "checkout_ui_mode": checkout_ui_mode,
    }
    if warning:
        result["warning"] = warning
    return result
