#!/usr/bin/env python3
r"""PayPal 协议提取核心 -- 三段式代理提链器。

从 ``gen_pp_link.py`` 纯搬迁拆分（零行为变化）。本模块拥有:

* ``PPLinkExtractor`` -- 三段式代理提链核心
  (checkout → stripe init/PM/confirm → approve/poll/redirect)

**跨泳道共享**的那部分支付能力（会话工厂、Checkout 原语、币种表、供应商阶段
顺序、五个失败词汇类、诊断助手）已于 2026-10-08 搬到中性的
``sms_tool/payment/wire.py``（逐字搬迁、逐符号 AST 等价）。本模块**再导出**
它们，所以历史导入与 ``patch(...)`` 目标不变；定义只归 ``payment_wire`` 一处。
见 ``docs/architecture.md`` 的 Boundary Rule 20。

依赖方向: ``gen_pp_link`` → 本模块; 本模块不得 import ``gen_pp_link``。
本模块 → ``payment_wire``（单向）；中性内核不得反向依赖本模块。
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

from ..proxy.entry import normalize_proxy_url
from ..payment.pp_link_helpers import (
    DEFAULT_STRIPE_PK,
    RETRY_ATTEMPTS,
    _SIDE_EFFECT_STAGES,
    is_paypal_ba_approve_url,
    extract_ba_token,
    resolve_external_redirect,
    stripe_amount_details,
)

from ..payment.checkout_contract import (
    PLUS_TRIAL_CAMPAIGN_ID,
    CheckoutRequestContract,
)

from .proxy import (
    PayPalProxyState,
    is_retryable_network_error,
    redact_proxy_url,
)

from . import extract_approve as _extract_approve
from . import extract_checkout as _extract_checkout
from . import extract_proxy as _extract_proxy
from . import extract_stripe as _extract_stripe

# ─── 常量 ────────────────────────────────────────────────────────────────────

# 本模块位于 ``sms_tool/paypal/``，项目根要**再上两层**（``sms_tool`` 的父目录）。
# 迁移前它在 ``sms_tool/paypal_extract.py``，``parent.parent`` 恰好是项目根；搬进子包
# 后少一层会让默认的代理健康状态指向 ``sms_tool/runtime/paypal_proxy_state.json``。
PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


# ─── 共享支付内核（定义在 payment_wire；此处再导出）──────────────────────────
#
# 这些符号的**定义**已搬到中性的 ``payment_wire``：UPI 泳道、账号支付资格、
# capability probe 与 PayPal 链接共用同一份会话工厂、Checkout 原语、币种表与
# 失败词汇，所以不再挂在以 PayPal 命名的模块下。本模块仍是 PayPal 提链器
# ``PPLinkExtractor`` 的归属模块，并且是这些符号的兼容面。
#
# ``PPLinkExtractor._build_stage_session`` 的委托仍在本模块解析
# ``_new_session``，所以 ``patch.object(paypal_extract, "_new_session", ...)``
# 继续生效。各阶段函数已拆到 ``extract_*`` 兄弟模块（2026-12-20 深扫 D2），
# 它们各自直接引用 ``payment.wire`` 的原语；``_checkout_post`` 留作本模块的
# 再导出面（直接调用与测试），打 ``curl_requests`` 模块对象的补丁两边都看得到。
from ..payment.wire import (
    CURRENCY_MAP,
    CheckoutApprovalBlockedError,
    CheckoutNotZeroDueError,
    PaymentOutcomeUnknownError,
    PayPalHttpError,
    _PROVIDER_STAGES,
    _new_session,
)

# 只为**外部**消费者保留的再导出（本模块自身不再引用它们）：
# ``patch.object(paypal_extract.curl_requests, "post", ...)`` 打的是 curl_cffi
# **模块对象**本身，与 ``payment_wire`` 看到的是同一个对象；
# ``_checkout_device_id`` / ``_checkout_get`` 由测试直接调用。
from ..payment.wire import (  # noqa: F401
    _checkout_device_id,
    _checkout_get,
    _checkout_post,
    curl_requests,
    requests,
)


# ─── 核心流程 ──────────────────────────────────────────────────────────────────


class PPLinkExtractor:
    """三段式代理提链器。"""

    def __init__(
        self,
        access_token: str,
        checkout_proxy: str = "",
        provider_proxy: str = "",
        stripe_init_proxy: str = "",
        payment_method_proxy: str = "",
        confirm_proxy: str = "",
        approve_proxy: str = "",
        promotion_proxy: str = "",
        target_country: str = "DE",
        checkout_country: str = "",
        stripe_pk: str = "",
        require_zero: bool = True,
        emit: Any = None,
        cookie_header: str = "",
        promotion_taxes: bool = False,
        promo_campaign_id: str = PLUS_TRIAL_CAMPAIGN_ID,
        preflight_proxy_check: bool = False,
        rotate_proxy_sessions: bool = False,
        proxy_probe_timeout: float = 12,
        max_stage_retries: int = RETRY_ATTEMPTS,
        max_checkout_retries: int = RETRY_ATTEMPTS,
        proxy_state: PayPalProxyState | None = None,
        stage_proxy_countries: dict[str, str] | None = None,
        device_id: str = "",
        billing_variant: int | None = None,
        fingerprint_profile: str = "",
    ):
        self.access_token = access_token
        self.checkout_proxy = normalize_proxy_url(checkout_proxy)
        self.provider_proxy = normalize_proxy_url(provider_proxy)
        self.stripe_init_proxy = normalize_proxy_url(stripe_init_proxy or provider_proxy)
        self.payment_method_proxy = normalize_proxy_url(payment_method_proxy or provider_proxy)
        self.confirm_proxy = normalize_proxy_url(confirm_proxy or provider_proxy)
        self.approve_proxy = normalize_proxy_url(approve_proxy or provider_proxy)
        # Promotion stage: apply the 0-due promo to the *existing* checkout via
        # POST /backend-api/payments/checkout/update, routed through a
        # promo-eligible region egress. Empty => stage disabled (behaviour
        # unchanged). This is what makes "0元 + PayPal" possible on one session:
        # the checkout is created in a PayPal region, then the promo is attached
        # from a promo-eligible region.
        self.promotion_proxy = normalize_proxy_url(promotion_proxy)
        self.enable_promotion = bool(self.promotion_proxy)
        self.promotion_taxes = bool(promotion_taxes)
        self.promo_campaign_id = str(promo_campaign_id or PLUS_TRIAL_CAMPAIGN_ID)
        self.target_country = target_country.upper()
        # Billing identity variant. ``None`` means "reserve one on first use":
        # ``_sync_tax_region`` and ``_create_payment_method`` are two stages of
        # the *same* checkout and must agree, so the reservation is cached on
        # this instance rather than made per call. Resolved lazily so an
        # extractor that never reaches Stripe never touches the cursor file.
        self._billing_variant = billing_variant
        self.checkout_country = (checkout_country or target_country).upper()
        self.currency = CURRENCY_MAP.get(self.target_country, "EUR")
        self.checkout_currency = CURRENCY_MAP.get(self.checkout_country, "USD")
        self.stripe_pk = stripe_pk or DEFAULT_STRIPE_PK
        self.require_zero = require_zero
        self.emit = emit or (lambda step, msg, **kw: None)
        self.cookie_header = cookie_header or ""
        self.runtime_version = "6f8494a281"
        self.stripe_js_id = str(uuid.uuid4())
        self.elements_session_id = f"elements_session_{uuid.uuid4().hex[:11]}"
        self.elements_session_config_id = str(uuid.uuid4())
        self.preflight_proxy_check = bool(preflight_proxy_check)
        self.rotate_proxy_sessions = bool(rotate_proxy_sessions)
        self.proxy_probe_timeout = max(1.0, float(proxy_probe_timeout or 12))
        self.max_stage_retries = max(1, int(max_stage_retries or RETRY_ATTEMPTS))
        self.max_checkout_retries = max(1, int(max_checkout_retries or RETRY_ATTEMPTS))
        self.device_id = str(device_id or uuid.uuid4())
        self.fingerprint_profile = str(fingerprint_profile or "").strip()
        self.last_retry_error: dict[str, Any] = {}
        self.workflow_attempt = 0
        self.promotion_applied = False
        self._stripe_session: Any = None
        self._chatgpt_session: Any = None
        self.proxy_state = proxy_state or PayPalProxyState(
            Path(PROJECT_ROOT) / "runtime" / "paypal_proxy_state.json",
            enabled=False,
        )
        _raw_countries: object = stage_proxy_countries
        countries: dict = _raw_countries if isinstance(_raw_countries, dict) else {}
        self.stage_proxy_countries = {
            "checkout": str(countries.get("checkout") or self.checkout_country).upper(),
            "promotion": str(countries.get("promotion") or "").upper(),
            "provider": str(countries.get("provider") or self.target_country).upper(),
            "stripe_init": str(
                countries.get("stripe_init") or countries.get("provider") or self.target_country
            ).upper(),
            "payment_method": str(
                countries.get("payment_method") or countries.get("provider") or self.target_country
            ).upper(),
            "confirm": str(countries.get("confirm") or countries.get("provider") or self.target_country).upper(),
            "approve": str(countries.get("approve") or self.target_country).upper(),
        }
        self.proxy_exits: dict[str, dict[str, Any]] = {}
        self._active_stage = ""

    def _log(self, step: str, msg: str, **kw):
        self.emit(step, msg, **kw)

    @staticmethod
    def _close_session_handle(session: Any) -> None:
        if session is None:
            return
        close_fn = getattr(session, "close", None)
        if callable(close_fn):
            try:
                close_fn()
            except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
                pass

    def close(self) -> None:
        """Close owned Stripe and ChatGPT libcurl sessions idempotently."""
        stripe_sess, self._stripe_session = getattr(self, "_stripe_session", None), None
        chat_sess, self._chatgpt_session = getattr(self, "_chatgpt_session", None), None
        self._close_session_handle(stripe_sess)
        if chat_sess is not stripe_sess:
            self._close_session_handle(chat_sess)

    def __enter__(self) -> "PPLinkExtractor":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _tb: Any) -> None:
        self.close()

    def _build_stage_session(self, proxy: str) -> Any:
        return _extract_proxy.build_stage_session(self, proxy, new_session=_new_session)

    def _reset_stripe_context(self) -> None:
        return _extract_proxy.reset_stripe_context(self)

    def _reset_workflow_context(self) -> None:
        return _extract_proxy.reset_workflow_context(self)

    def _approve_session(self) -> Any:
        return _extract_proxy.approve_session(self)

    def _fresh_approval_sentinel(self, session: Any) -> dict[str, str]:
        return _extract_proxy.fresh_approval_sentinel(self, session)

    def _set_stripe_proxy(self, proxy: str) -> Any:
        return _extract_proxy.set_stripe_proxy(self, proxy)

    def _prepare_stage_proxy(self, stage: str, proxy: str, attempt: int = 1) -> str:
        return _extract_proxy.prepare_stage_proxy(self, stage, proxy, attempt)

    def _record_stage_result(self, stage: str, proxy: str, success: bool, reason: str = "") -> None:
        return _extract_proxy.record_stage_result(self, stage, proxy, success, reason)

    # ─── Stage 1: Checkout (JP/TH 代理) ───────────────────────────────────

    def _checkout_contract(self) -> CheckoutRequestContract:
        return _extract_checkout.checkout_contract(self)

    def _create_checkout(self) -> dict:
        return _extract_checkout.create_checkout(self)

    # ─── Stage 1.5: Promotion update (促销可用区代理) ──────────────────────

    def _checkout_page_url(self, cs_id: str, processor_entity: str) -> str:
        return _extract_checkout.checkout_page_url(self, cs_id, processor_entity)

    def checkout_update_promotion(self, cs_id: str, processor_entity: str) -> bool:
        return _extract_checkout.checkout_update_promotion(self, cs_id, processor_entity)

    def _billing_identity(self) -> dict:
        return _extract_checkout.billing_identity(self)

    def _checkout_update_taxes(self, cs_id: str, processor_entity: str) -> bool:
        return _extract_checkout.checkout_update_taxes(self, cs_id, processor_entity)

    # ─── Stage 2: Stripe init + create PM + confirm (目标国代理) ───────────

    def _stripe_init(self, cs_id: str, *, enforce_zero: bool | None = None) -> dict:
        return _extract_stripe.stripe_init(self, cs_id, enforce_zero=enforce_zero)

    def _create_payment_method(self, cs_id: str) -> str:
        return _extract_stripe.create_payment_method(self, cs_id)

    def _stripe_confirm(self, cs_id: str, pm_id: str, init: dict) -> dict:
        return _extract_stripe.stripe_confirm(self, cs_id, pm_id, init)

    # ─── Stage 3: Approve (目标国代理) + 轮询 redirect ─────────────────────

    def _chatgpt_approve(self, cs_id: str, processor_entity: str):
        return _extract_approve.chatgpt_approve(self, cs_id, processor_entity)

    def _poll_payment_page(self, cs_id: str, timeout_seconds: float = 45) -> str:
        return _extract_approve.poll_payment_page(self, cs_id, timeout_seconds)

    def _run_provider_stages(self, cs_id: str) -> tuple[dict, str, dict]:
        base_proxies = {
            "provider": self.provider_proxy,
            "stripe_init": self.stripe_init_proxy,
            "payment_method": self.payment_method_proxy,
            "confirm": self.confirm_proxy,
        }
        last_error: Exception | None = None
        for attempt in range(1, self.max_stage_retries + 1):
            # Each request stage claims ``_active_stage`` itself, so an
            # unclaimed marker means no provider request was sent yet.
            self._active_stage = ""
            prep_stage = ""
            try:
                # Egress preparation issues no provider request, so a failure
                # here is always safe to retry -- including for ``confirm``.
                for prep_stage in _PROVIDER_STAGES:
                    setattr(
                        self,
                        f"{prep_stage}_proxy",
                        self._prepare_stage_proxy(prep_stage, base_proxies[prep_stage], attempt),
                    )
                prep_stage = ""
                self._reset_stripe_context()
                self._close_session_handle(getattr(self, "_stripe_session", None))
                self._stripe_session = self._build_stage_session(self.stripe_init_proxy)
                try:
                    init = self._stripe_init(cs_id, enforce_zero=False)
                except TypeError as exc:
                    # Preserve compatibility with lightweight injected stage
                    # functions that still expose the pre-qualification
                    # signature.
                    if "enforce_zero" not in str(exc):
                        raise
                    init = self._stripe_init(cs_id)
                stripe_hosted_url = str(init.get("stripe_hosted_url") or "")
                self._log("stripe_init", f"stripe_hosted_url={stripe_hosted_url[:80]}...")
                pm_id = self._create_payment_method(cs_id)
                confirm_data = self._stripe_confirm(cs_id, pm_id, init)
                for stage, proxy in (
                    ("provider", self.provider_proxy),
                    ("stripe_init", self.stripe_init_proxy),
                    ("payment_method", self.payment_method_proxy),
                    ("confirm", self.confirm_proxy),
                ):
                    self._record_stage_result(stage, proxy, True)
                return init, stripe_hosted_url, confirm_data
            except Exception as exc:
                last_error = exc
                stage = self._active_stage or prep_stage or "provider"
                failed_proxy = getattr(self, f"{stage}_proxy", self.provider_proxy)
                self._record_stage_result(stage, failed_proxy, False, str(exc))
                # confirm 是副作用阶段：请求可能已被 Stripe 接收并生效，
                # 网络抖动返回 5xx/超时时重试会重复发起支付意图。
                # 对齐 wallet_provider 的约定 —— 副作用阶段失败一律不重试，
                # 由上层标记 unknown 并要求对账后再决定是否重试。
                if not prep_stage and stage in _SIDE_EFFECT_STAGES and not isinstance(exc, PayPalHttpError):
                    self._log(
                        stage,
                        f"side-effect stage '{stage}' failed after request was sent; "
                        "not retrying to avoid duplicate payment. Requires reconciliation.",
                    )
                    raise PaymentOutcomeUnknownError(
                        f"{stage}_outcome_unknown: {exc}",
                        stage=stage,
                        error_code=f"{stage}_outcome_unknown",
                    ) from exc
                retryable = (
                    bool(getattr(exc, "retryable", False))
                    or is_retryable_network_error(exc)
                    or "proxy_preflight_failed" in str(exc)
                )
                self._log(stage, f"stage attempt {attempt}/{self.max_stage_retries} failed: {exc}")
                if not retryable or attempt >= self.max_stage_retries:
                    raise
                self._log(stage, "retrying provider stages with new proxy sessions")
        assert last_error is not None
        raise last_error

    def _prepare_approve_proxy(self) -> None:
        return _extract_approve.prepare_approve_proxy(self)

    def _approve_and_poll(self, cs_id: str, processor_entity: str) -> str:
        return _extract_approve.approve_and_poll(self, cs_id, processor_entity)

    # ─── 主流程 ────────────────────────────────────────────────────────────

    def _extract_once(self) -> dict:
        """Run one isolated Checkout -> confirm -> approve workflow."""
        checkout = self._create_checkout()
        cs_id = checkout["cs_id"]
        processor_entity = checkout["processor_entity"]

        # ``oaics_`` is ChatGPT's native Checkout contract, not a Stripe
        # payment-page session. It is already a usable checkout link and must
        # never be sent to Stripe's /payment_pages/{id}/init endpoint.
        if cs_id.startswith("oaics_"):
            if self.enable_promotion:
                self.promotion_applied = self.checkout_update_promotion(cs_id, processor_entity)
            return {
                "ok": True,
                "link_type": "chatgpt_checkout_link",
                "url": self._checkout_page_url(cs_id, processor_entity),
                "ba_token": "",
                "cs_id": cs_id,
                "amount": None,
                "currency": self.checkout_currency,
                "target_country": self.target_country,
                "checkout_country": self.checkout_country,
                "side_effect_started": False,
                "checkout_proxy": redact_proxy_url(self.checkout_proxy),
                "promotion_proxy": redact_proxy_url(self.promotion_proxy),
                "promotion_applied": self.promotion_applied,
                "provider_proxy": "",
                "stripe_init_proxy": "",
                "payment_method_proxy": "",
                "confirm_proxy": "",
                "approve_proxy": "",
                "proxy_exits": self.proxy_exits,
                "workflow_attempt": self.workflow_attempt,
            }

        # Stage 2: Stripe init + create PM + confirm. Each stage can use its own
        # egress while the Stripe session keeps its cookies and identifiers.
        init, stripe_hosted_url, confirm_data = self._run_provider_stages(cs_id)

        # Standard flow: confirm is followed by exactly one approval submission.
        # A redirect returned by confirm is only a hint; approval remains the
        # authoritative ChatGPT checkout transition.
        self._log("approve", "confirm 完成，提交 ChatGPT checkout approval")
        try:
            redirect_url = self._approve_and_poll(cs_id, processor_entity)
        except PaymentOutcomeUnknownError:
            raise
        except CheckoutApprovalBlockedError:
            # A blocked approval invalidates this Checkout. Never downgrade it
            # to a hosted link and never retry approval on the same session;
            # the outer workflow rebuilds a fresh Checkout.
            raise
        except CheckoutNotZeroDueError:
            raise
        except Exception as e:
            if not stripe_hosted_url:
                raise
            self.proxy_state.record_pair_result(
                self.checkout_proxy,
                self.provider_proxy,
                self.approve_proxy,
                False,
                "approve_fallback_to_hosted",
            )
            self._log("approve", f"approve 前置失败，降级返回 stripe_hosted_url: {e}")
            return {
                "ok": True,
                "link_type": "stripe_hosted",
                "url": stripe_hosted_url,
                "ba_token": "",
                "cs_id": cs_id,
                "amount": stripe_amount_details(init).get("amount"),
                "currency": self.currency,
                "target_country": self.target_country,
                "checkout_country": self.checkout_country,
            }

        # Stage 3: 跟随 redirect 提取 PayPal BA approve URL
        # 复用 Stripe session 保持 cookies
        if not is_paypal_ba_approve_url(redirect_url):
            self._log("redirect", f"跟随 redirect 链提取 BA URL: {redirect_url[:80]}...")
            redirect_url = resolve_external_redirect(self._stripe_session, redirect_url)

        if not is_paypal_ba_approve_url(redirect_url):
            # confirm or approve already ran by this point, so a missing BA URL
            # is an unresolved authorization rather than a clean failure.
            raise PaymentOutcomeUnknownError(
                f"未提取到 PayPal BA approve URL: {redirect_url[:200]}",
                stage="follow_redirect",
                error_code="ba_redirect_outcome_unknown",
            )

        ba_token = extract_ba_token(redirect_url)
        self._log("done", "Payment approval token captured")
        self.proxy_state.record_pair_result(
            self.checkout_proxy,
            self.provider_proxy,
            self.approve_proxy,
            True,
        )

        return {
            "ok": True,
            "link_type": "paypal_ba_approve",
            "url": redirect_url,
            "ba_token": ba_token,
            "cs_id": cs_id,
            "amount": stripe_amount_details(init).get("amount"),
            "currency": self.currency,
            "target_country": self.target_country,
            "checkout_country": self.checkout_country,
            "checkout_proxy": redact_proxy_url(self.checkout_proxy),
            "promotion_proxy": redact_proxy_url(self.promotion_proxy),
            "provider_proxy": redact_proxy_url(self.provider_proxy),
            "stripe_init_proxy": redact_proxy_url(self.stripe_init_proxy),
            "payment_method_proxy": redact_proxy_url(self.payment_method_proxy),
            "confirm_proxy": redact_proxy_url(self.confirm_proxy),
            "approve_proxy": redact_proxy_url(self.approve_proxy),
            "proxy_exits": self.proxy_exits,
            "promotion_applied": self.promotion_applied,
            "workflow_attempt": self.workflow_attempt,
            "last_retry_error": self.last_retry_error,
        }

    def extract(self) -> dict:
        """Run the complete workflow, rebuilding Checkout after an explicit block."""
        try:
            for attempt in range(1, self.max_checkout_retries + 1):
                self.workflow_attempt = attempt
                self._reset_workflow_context()
                try:
                    result = self._extract_once()
                    result["workflow_attempt"] = self.workflow_attempt
                    result["last_retry_error"] = dict(self.last_retry_error or {})
                    return result
                except CheckoutApprovalBlockedError as exc:
                    self.last_retry_error = {
                        "error_code": exc.error_code,
                        "error_stage": exc.error_stage,
                        "retryable": True,
                        **exc.diagnostic(),
                    }
                    self._log(
                        "approve",
                        f"checkout approval blocked; rebuilding OpenAI Checkout ({attempt}/{self.max_checkout_retries})",
                        **self.last_retry_error,
                    )
                    if attempt >= self.max_checkout_retries:
                        raise
            raise RuntimeError("paypal checkout workflow exhausted")
        finally:
            self.close()
