"""Confirm/init payload builders and Stripe ctx helpers extracted from `stripe.py`."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from typing import Any
from ..transport import endpoints
from ..payment.pp_link_helpers import STRIPE_VERSION
import secrets
import uuid
from ._extract import _upi_confirm_amounts, _upi_display_amounts, _upi_extract_payment_amount
from .constants import UPI_REFERENCE_STRIPE_RUNTIME_VERSION, UPI_REFERENCE_STRIPE_VERSION
from .env import _emit, _env_bool
from .session import _upi_runtime_version
from .browser import _upi_browser_id


_UPI_CTX_CARRY_KEYS: tuple[str, ...] = ("passive_captcha", "guid", "muid", "sid")


def _upi_elements_session_params(ctx: Mapping[str, Any]) -> dict[str, str]:
    """``elements_session_client`` 公共参数（init / confirm / poll 三处复用）。"""
    return {
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[session_id]": str(
            ctx.get("elements_session_id") or f"elements_session_{uuid.uuid4().hex[:11]}"
        ),
        "elements_session_client[stripe_js_id]": str(ctx.get("stripe_js_id") or uuid.uuid4()),
        "elements_session_client[locale]": str(ctx.get("locale") or "en"),
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_options_client[saved_payment_method][enable_save]": "never",
        "elements_options_client[saved_payment_method][enable_redisplay]": "never",
    }


def _upi_build_init_body(
    stripe_pk: str,
    fingerprint: Mapping[str, str],
    stripe_js_id: str,
) -> dict[str, str]:
    """custom 模式 Stripe init 载荷。"""
    return {
        "browser_locale": str(fingerprint.get("locale") or "en-IN"),
        "browser_timezone": str(fingerprint.get("timezone") or "Asia/Kolkata"),
        "elements_session_client[client_betas][0]": "custom_checkout_server_updates_1",
        "elements_session_client[client_betas][1]": "custom_checkout_manual_approval_1",
        "elements_session_client[elements_init_source]": "custom_checkout",
        "elements_session_client[referrer_host]": "chatgpt.com",
        "elements_session_client[stripe_js_id]": stripe_js_id,
        "elements_session_client[locale]": str(fingerprint.get("elements_locale") or "en"),
        "elements_session_client[is_aggregation_expected]": "false",
        "elements_options_client[saved_payment_method][enable_save]": "never",
        "elements_options_client[saved_payment_method][enable_redisplay]": "never",
        "key": stripe_pk,
        "_stripe_version": STRIPE_VERSION,
    }


def _upi_passive_captcha_config(init_payload: Any) -> dict[str, str]:
    """提取 Stripe 的 passive hCaptcha ``site_key`` / ``rqdata``。

    Stripe 的 ``payment_pages/init`` 顶层带 ``site_key`` + ``rqdata``（被动
    hCaptcha 配置）；参考实现从 ``elements.passive_captcha`` 读同一组值。
    两处都接受，缺失时返回空 dict（调用方按可选字段降级）。
    """
    if not isinstance(init_payload, Mapping):
        return {}
    site_key = str(init_payload.get("site_key") or "").strip()
    rqdata = str(init_payload.get("rqdata") or "").strip()
    nested = init_payload.get("passive_captcha")
    if isinstance(nested, Mapping):
        site_key = str(nested.get("site_key") or site_key).strip()
        rqdata = str(nested.get("rqdata") or rqdata).strip()
    if not site_key:
        return {}
    return {"site_key": site_key, "rqdata": rqdata}


def _upi_passive_captcha_fields(
    init_payload: Any,
    *,
    proxy: str = "",
    locale: str = "en-US",
    timeout_ms: int = 120000,
) -> dict[str, str] | None:
    """求解 Stripe 被动 hCaptcha，返回 confirm 需要的字段。

    参考实现实测（HAR #473/#500/#609）：confirm 缺少 ``passive_captcha_token``
    时 Stripe **不会**在前置校验报错，而是在支付设置阶段返回
    ``setup_attempt_failed`` / ``generic_decline``。token 无法离线伪造，
    必须跑完下发的挑战；本仓已有 Playwright 求解器
    （``captcha_solver._solve_hcaptcha``），直接复用而不另植一份。

    与 attestation/sentinel 同样的容错语义：求解失败/无 site_key 按可选字段
    降级返回 ``{}``（confirm 照常进行，只是缺 token）；显式关闭时返回
    ``None``，调用方据此**完全不新增字段**，保持旧行为。
    """
    if _env_bool("UPI_HCAPTCHA_DISABLE", False) or not _env_bool("UPI_PASSIVE_CAPTCHA", True):
        return None
    cfg = _upi_passive_captcha_config(init_payload)
    if not cfg.get("site_key"):
        _emit("captcha", "init 无 passive site_key，confirm 将缺 passive_captcha_token")
        return {}
    try:
        from ..browser.captcha_solver import _solve_hcaptcha
    except ImportError as exc:
        _emit("captcha", f"求解器不可用（非致命）: {type(exc).__name__}")
        return {}
    _emit("captcha", "开始求解 Stripe 被动 hCaptcha...")
    try:
        token, ekey = _solve_hcaptcha(
            site_key=cfg["site_key"],
            rqdata=cfg.get("rqdata", ""),
            proxy=proxy,
            headless=True,
            timeout_ms=timeout_ms,
            locale=locale,
        )
    except Exception as exc:
        _emit("captcha", f"被动 hCaptcha 失败（非致命）: {type(exc).__name__}: {str(exc)[:120]}")
        return {}
    if not token:
        _emit("captcha", "被动 hCaptcha 未返回 token")
        return {}
    out = {"passive_captcha_token": str(token)}
    if ekey:
        out["passive_captcha_ekey"] = str(ekey)
    _emit("captcha", f"被动 hCaptcha token 就绪（len={len(str(token))}, ekey={'有' if ekey else '无'}）")
    return out


def _upi_apply_passive_captcha(body: dict[str, str], ctx: Mapping[str, Any]) -> None:
    """把已求解的被动 hCaptcha 字段并入 confirm 载荷。

    ``reference_shape`` 分支原本在 ``passive`` 之前就 ``return``，于是**求解成功
    的 token 被直接丢掉**：2026-09-30 实测 solver 已解出 4071 字符 token
    （``[captcha] solved token_len=4071``），但 confirm 体里既没有
    ``passive_captcha_token`` 也没有 ``passive_captcha_ekey``，Stripe 随即在
    「建立支付方式」阶段回 ``generic_decline``（``setup_intent.last_setup_error``
    = ``The latest attempt to set up the payment method has failed.``）——
    正是本仓 ``pipeline.py`` 里那句注释预言的结果：白花一轮 120s 求解，再把结果扔了。

    参考实现不带这两个字段，只是因为它的 HAR 抓包那次 confirm 没触发被动验证；
    「参考没发」不等于「这两个字段不该发」，所以它不属于「参考字段集」的取舍范围。
    """
    passive = ctx.get("passive_captcha")
    if not isinstance(passive, Mapping):
        return
    if passive.get("passive_captcha_token"):
        body["passive_captcha_token"] = str(passive["passive_captcha_token"])
    # 参考实现无条件带该键（即使为空），Stripe 也接受空值。
    body["passive_captcha_ekey"] = str(passive.get("passive_captcha_ekey") or "")


def _build_reference_confirm_body(
    *,
    cs_id: str,
    stripe_pk: str,
    ctx: Mapping[str, Any],
    processor_entity: str,
    pm_id: str,
    return_url: str,
    expected_amount: Any,
    init_payload: Mapping[str, Any],
) -> dict[str, str]:
    """Reference (upi-zero-link) confirm body: separately-created PM by id.

    Exact field set of the reference confirm body: the ``custom_checkout`` beta
    API version and none of the extra custom-mode fields (consent /
    last_displayed_line_item_group_details / guid-muid-sid / elements session
    params) this project historically added. The passive hCaptcha pair is
    **not** part of that trade-off: the reference omitted it only because its
    capture did not trigger the challenge, and dropping a solved token is
    exactly what makes Stripe answer ``generic_decline``. Split out of
    :func:`_upi_build_confirm_body`.
    """
    body: dict[str, str] = {
        "eid": "NA",
        "payment_method": pm_id,
        "expected_amount": str(expected_amount),
        "tax_id_collection[purchasing_as_business]": "false",
        "expected_payment_method_type": "upi",
        "return_url": return_url or f"{endpoints.CHATGPT_BASE}/checkout/{processor_entity}/{cs_id}",
        "key": stripe_pk,
        "_stripe_version": UPI_REFERENCE_STRIPE_VERSION,
        "version": UPI_REFERENCE_STRIPE_RUNTIME_VERSION,
        "client_attribution_metadata[client_session_id]": str(
            ctx.get("client_session_id") or ctx.get("stripe_js_id") or ""
        ),
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "client_attribution_metadata[merchant_integration_source]": "checkout",
        "client_attribution_metadata[merchant_integration_version]": "custom_checkout",
        "client_attribution_metadata[payment_method_selection_flow]": "merchant_specified",
        "client_attribution_metadata[checkout_config_id]": str(ctx.get("config_id") or uuid.uuid4()),
        "link_brand": "link",
    }
    init_checksum = str(init_payload.get("init_checksum") or ctx.get("init_checksum") or "")
    if init_checksum:
        body["init_checksum"] = init_checksum
    _upi_apply_passive_captcha(body, ctx)
    return body


def _confirm_inline_pm_fields(
    *,
    billing: Mapping[str, str],
    ctx: Mapping[str, Any],
    cs_id: str,
    payment_method_selection_flow: str,
) -> dict[str, str]:
    """Inline ``payment_method_data[*]`` fields for the custom confirm body.

    Split out of :func:`_upi_build_confirm_body`; the caller merges the result
    with ``body.update(...)`` exactly as the inline block did.
    """
    fields: dict[str, str] = {
        "payment_method_data[type]": "upi",
        "payment_method_data[allow_redisplay]": "limited",
        "payment_method_data[billing_details][name]": str(billing.get("name") or ""),
        "payment_method_data[billing_details][email]": str(billing.get("email") or ""),
        "payment_method_data[billing_details][address][country]": str(billing.get("country") or "IN"),
        "payment_method_data[billing_details][address][line1]": str(billing.get("line1") or ""),
        "payment_method_data[billing_details][address][city]": str(billing.get("city") or ""),
        "payment_method_data[billing_details][address][postal_code]": str(billing.get("postal_code") or ""),
        "payment_method_data[payment_user_agent]": (
            f"stripe.js/{_upi_runtime_version()}; stripe-js-v3/{_upi_runtime_version()}; "
            "payment-element; deferred-intent"
        ),
        "payment_method_data[referrer]": endpoints.CHATGPT_BASE,
        "payment_method_data[time_on_page]": str(secrets.randbelow(37000) + 18000),
        "payment_method_data[client_attribution_metadata][checkout_session_id]": cs_id,
        "payment_method_data[client_attribution_metadata][client_session_id]": str(ctx.get("stripe_js_id") or ""),
        "payment_method_data[client_attribution_metadata][elements_session_id]": str(
            ctx.get("elements_session_id") or ""
        ),
        "payment_method_data[client_attribution_metadata][elements_session_config_id]": str(
            ctx.get("elements_session_config_id") or ""
        ),
        "payment_method_data[client_attribution_metadata][merchant_integration_source]": "elements",
        "payment_method_data[client_attribution_metadata][merchant_integration_subtype]": "payment-element",
        "payment_method_data[client_attribution_metadata][merchant_integration_version]": "2021",
        "payment_method_data[client_attribution_metadata][payment_intent_creation_flow]": "deferred",
        "payment_method_data[client_attribution_metadata][payment_method_selection_flow]": str(
            payment_method_selection_flow
        ),
    }
    if billing.get("state"):
        fields["payment_method_data[billing_details][address][state]"] = str(billing["state"])
    if billing.get("line2"):
        fields["payment_method_data[billing_details][address][line2]"] = str(billing["line2"])
    return fields


def _upi_build_confirm_body(
    *,
    cs_id: str,
    stripe_pk: str,
    ctx: Mapping[str, Any],
    processor_entity: str,
    init_payload: Mapping[str, Any],
    billing: Mapping[str, str],
    fingerprint: Mapping[str, str],
    pm_id: str = "",
    inline_pm: bool = True,
    return_url: str = "",
    payment_method_selection_flow: str = "automatic",
    reference_shape: bool = False,
) -> dict[str, str]:
    """构造 custom 模式 confirm 载荷。

    相比旧实现补齐的字段（全部是 custom 模式专属）:

    * ``expected_amount`` / ``expected_amount_on_bca`` —— 金额一致性校验,
      缺失会被 Stripe 判为客户端伪造。
    * ``last_displayed_line_item_group_details[*]`` —— 屏幕上显示的行项目金额。
    * ``consent[terms_of_service] = accepted``
    * ``link_brand``
    * ``guid`` / ``muid`` / ``sid`` / ``version``（Stripe.js 身份三元组）
    * ``client_attribution_metadata[*]`` 全套
    * ``init_checksum`` —— 旧实现读了 ``init`` 局部变量, 但 ``init`` 只在税区
      更新成功时才被重新赋值, 该路径下才存在。

    ``inline_pm=True`` 走 ``payment_method_data[*]`` 内联（``UPI_CONFIRM_INLINE_PM``
    默认口径）, 否则引用已创建的 ``pm_id``。
    """
    expected_amount, expected_amount_on_bca = _upi_confirm_amounts(init_payload, ctx.get("checkout_amount"))
    displayed = _upi_display_amounts(init_payload)
    if reference_shape:
        return _build_reference_confirm_body(
            cs_id=cs_id,
            stripe_pk=stripe_pk,
            ctx=ctx,
            processor_entity=processor_entity,
            pm_id=pm_id,
            return_url=return_url,
            expected_amount=expected_amount,
            init_payload=init_payload,
        )
    body: dict[str, str] = {
        "eid": "NA",
        "expected_amount": expected_amount,
        "expected_payment_method_type": "upi",
        "return_url": return_url or f"{endpoints.CHATGPT_BASE}/checkout/{processor_entity}/{cs_id}",
        "_stripe_version": STRIPE_VERSION,
        "guid": str(ctx.get("guid") or _upi_browser_id()),
        "muid": str(ctx.get("muid") or _upi_browser_id()),
        "sid": str(ctx.get("sid") or _upi_browser_id()),
        "key": stripe_pk,
        "version": str(ctx.get("runtime_version") or _upi_runtime_version()),
        "init_checksum": str(init_payload.get("init_checksum") or ctx.get("init_checksum") or ""),
        "client_attribution_metadata[client_session_id]": str(
            ctx.get("client_session_id") or ctx.get("stripe_js_id") or ""
        ),
        "client_attribution_metadata[checkout_session_id]": cs_id,
        "client_attribution_metadata[merchant_integration_source]": "checkout",
        "client_attribution_metadata[merchant_integration_subtype]": "payment-element",
        "client_attribution_metadata[merchant_integration_version]": "custom_checkout",
        "client_attribution_metadata[payment_intent_creation_flow]": "deferred",
        "client_attribution_metadata[payment_method_selection_flow]": str(payment_method_selection_flow),
        "client_attribution_metadata[elements_session_id]": str(ctx.get("elements_session_id") or ""),
        "client_attribution_metadata[elements_session_config_id]": str(ctx.get("elements_session_config_id") or ""),
        "client_attribution_metadata[merchant_integration_additional_elements][0]": "payment",
        "client_attribution_metadata[merchant_integration_additional_elements][1]": "address",
        "consent[terms_of_service]": "accepted",
        "last_displayed_line_item_group_details[subtotal]": displayed["subtotal"],
        "last_displayed_line_item_group_details[total_exclusive_tax]": displayed["total_exclusive_tax"],
        "last_displayed_line_item_group_details[total_inclusive_tax]": displayed["total_inclusive_tax"],
        "last_displayed_line_item_group_details[total_discount_amount]": displayed["total_discount_amount"],
        "last_displayed_line_item_group_details[shipping_rate_amount]": displayed["shipping_rate_amount"],
        "link_brand": "link",
    }
    if expected_amount_on_bca:
        body["expected_amount_on_bca"] = expected_amount_on_bca
    if ctx.get("config_id"):
        body["client_attribution_metadata[checkout_config_id]"] = str(ctx["config_id"])
    body.update(_upi_elements_session_params(ctx))

    if inline_pm:
        body.update(
            _confirm_inline_pm_fields(
                billing=billing,
                ctx=ctx,
                cs_id=cs_id,
                payment_method_selection_flow=payment_method_selection_flow,
            )
        )
    else:
        body["payment_method"] = pm_id

    _upi_apply_passive_captcha(body, ctx)

    # ``browser_locale`` / ``browser_timezone`` are valid only on the init and
    # tax/customer update requests; Stripe's confirm rejects them with
    # ``parameter_unknown`` (measured live 2026-09-26). The reference confirm
    # body omits them, so they must not leak in through the shared params.
    return body


def _upi_build_ctx(init_payload: Any, fingerprint: Mapping[str, str], stripe_js_id: str) -> dict[str, Any]:
    """参考实现 ``build_ctx``: 汇总 confirm 需要的客户端身份与金额上下文。"""
    _raw_payload: object = init_payload
    payload: dict = _raw_payload if isinstance(_raw_payload, dict) else {}
    return {
        "stripe_js_id": str(payload.get("client_stripe_js_id") or stripe_js_id or uuid.uuid4()),
        "client_session_id": str(payload.get("client_stripe_js_id") or stripe_js_id or uuid.uuid4()),
        "guid": _upi_browser_id(),
        "muid": _upi_browser_id(),
        "sid": _upi_browser_id(),
        "elements_session_id": f"elements_session_{uuid.uuid4().hex[:11]}",
        "elements_session_config_id": str(payload.get("config_id") or uuid.uuid4()),
        "config_id": str(payload.get("config_id") or ""),
        "init_checksum": str(payload.get("init_checksum") or ""),
        "checkout_amount": _upi_extract_payment_amount(payload),
        "locale": str(fingerprint.get("elements_locale") or "en"),
        "currency": str(payload.get("currency") or "").lower(),
        "runtime_version": _upi_runtime_version(),
        "stripe_version": STRIPE_VERSION,
    }


def _upi_rebuild_ctx(
    previous: Mapping[str, Any],
    init_payload: Any,
    fingerprint: Mapping[str, str],
    stripe_js_id: str,
) -> dict[str, Any]:
    """重建 ctx，但不丢「已经付过代价拿到」的键（见 :data:`_UPI_CTX_CARRY_KEYS`）。"""
    ctx = _upi_build_ctx(init_payload, fingerprint, stripe_js_id)
    for key in _UPI_CTX_CARRY_KEYS:
        if previous.get(key):
            ctx[key] = previous[key]
    return ctx


def _upi_build_confirmation_token_body(
    *,
    cs_id: str,
    stripe_pk: str,
    billing: Mapping[str, str],
    ctx: Mapping[str, Any],
    elements: Mapping[str, Any],
    payment_method_types: Sequence[str],
) -> dict[str, str]:
    """Port of the reference ``_confirmation_token`` form (OAICS rail).

    Unlike the custom ``payment_pages/confirm`` body this one carries
    ``setup_future_usage`` + ``mandate_data[customer_acceptance]``. Stripe
    answers the custom confirm with ``400 parameter_unknown: mandate_data``
    (measured 2026-09-26), which is why a UPI SetupIntent created that way can
    still come back ``generic_decline``.
    """
    elements_session_id = str(elements.get("session_id") or ctx.get("elements_session_id") or "")
    elements_config_id = str(elements.get("config_id") or ctx.get("elements_session_config_id") or "")
    _customer = elements.get("customer")
    customer_obj: Mapping[str, Any] = _customer if isinstance(_customer, Mapping) else {}
    customer_id = str(customer_obj.get("id") or customer_obj.get("customer") or "")
    stripe_js_id = str(ctx.get("stripe_js_id") or "")
    methods = [str(m).lower() for m in (payment_method_types or []) if str(m).strip()]
    if not methods:
        methods = ["card", "link", "upi"]
    runtime_version = str(ctx.get("runtime_version") or _upi_runtime_version())
    attribution = {
        "merchant_integration_source": "elements",
        "merchant_integration_subtype": "payment-element",
        "merchant_integration_version": "2021",
        "payment_intent_creation_flow": "deferred",
        "payment_method_selection_flow": "merchant_specified",
        "elements_session_id": elements_session_id,
        "elements_session_config_id": elements_config_id,
        "merchant_integration_additional_elements[0]": "expressCheckout",
        "merchant_integration_additional_elements[1]": "payment",
        "merchant_integration_additional_elements[2]": "address",
    }
    body: dict[str, str] = {
        "payment_method_data[type]": "upi",
        "payment_method_data[allow_redisplay]": "limited",
        "payment_method_data[billing_details][name]": str(billing.get("name") or ""),
        "payment_method_data[billing_details][email]": str(billing.get("email") or ""),
        "payment_method_data[billing_details][address][line1]": str(billing.get("line1") or ""),
        "payment_method_data[billing_details][address][city]": str(billing.get("city") or ""),
        "payment_method_data[billing_details][address][country]": str(billing.get("country") or "IN"),
        "payment_method_data[billing_details][address][postal_code]": str(billing.get("postal_code") or ""),
        "payment_method_data[billing_details][address][state]": str(billing.get("state") or ""),
        "payment_method_data[payment_user_agent]": (
            f"stripe.js/{runtime_version}; stripe-js-v3/{runtime_version}; payment-element; deferred-intent"
        ),
        "payment_method_data[referrer]": endpoints.CHATGPT_BASE,
        "payment_method_data[time_on_page]": str(secrets.randbelow(37000) + 18000),
        "payment_method_data[guid]": str(ctx.get("guid") or _upi_browser_id()),
        "payment_method_data[muid]": str(ctx.get("muid") or _upi_browser_id()),
        "payment_method_data[sid]": str(ctx.get("sid") or _upi_browser_id()),
        "setup_future_usage": "off_session",
        "mandate_data[customer_acceptance][type]": "online",
        "mandate_data[customer_acceptance][online][infer_from_client]": "true",
        "client_context[currency]": "inr",
        "client_context[mode]": "subscription",
        "client_attribution_metadata[client_session_id]": stripe_js_id,
        "set_as_default_payment_method": "false",
        "key": stripe_pk,
        "_stripe_version": STRIPE_VERSION,
    }
    body["payment_method_data[client_attribution_metadata][checkout_session_id]"] = cs_id
    body["payment_method_data[client_attribution_metadata][client_session_id]"] = stripe_js_id
    for key, value in attribution.items():
        body[f"payment_method_data[client_attribution_metadata][{key}]"] = value
        body[f"client_attribution_metadata[{key}]"] = value
    if billing.get("line2"):
        body["payment_method_data[billing_details][address][line2]"] = str(billing["line2"])
    if billing.get("phone"):
        body["payment_method_data[billing_details][phone]"] = str(billing["phone"])
    for index, method in enumerate(methods):
        body[f"client_context[payment_method_types][{index}]"] = method
    if customer_id:
        body["client_context[customer]"] = customer_id
    return body
