"""Stripe / ChatGPT ID parsers, confirm payload extraction, and outcome classification."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from .native_handles import _NATIVE_PAYMENT_INTENT_FROM_CONFIRM

# ─── Stripe / ChatGPT ID parsers & outcome classification ───────────────────

_CS_ID_RE = re.compile(r"cs_(?:live|test)_[A-Za-z0-9_]+")
_OAICS_ID_RE = re.compile(r"oaics_[A-Za-z0-9_]+")
_CONFIRM_BLOCKED = frozenset({"blocked", "failed", "rejected", "not_approved", "declined"})
_FAILURE_KEYS = ("decline_code", "code", "message", "reason", "failure_reason", "failure_code", "type")

_DECLINE_ADVICE: dict[str, str] = {
    "do_not_honor": "发卡行未说明原因。请联系银行确认该卡已开通境外/网上/订阅扣款、额度够用，并核对账单地址与卡登记地址一致；先别连续重试，可换一张卡。",
    "generic_decline": "发卡行未说明原因。请联系银行确认该卡可用于境外网上扣款，再重试或换卡。",
    "insufficient_funds": "余额或额度不足，请充值后重试或换卡。",
    "card_velocity_exceeded": "短时间内尝试次数或金额超限，请稍后再试，或联系银行放宽限额。",
    "lost_card": "发卡行标记该卡已挂失，请换卡。",
    "stolen_card": "发卡行标记该卡不可用，请换卡。",
    "expired_card": "卡已过期，请换卡。",
    "incorrect_cvc": "安全码（CVC）不正确，请重新输入。",
    "incorrect_number": "卡号不正确，请重新输入。",
    "invalid_cvc": "安全码（CVC）不正确，请重新输入。",
    "invalid_expiry_month": "有效期月份不正确，请重新输入。",
    "invalid_expiry_year": "有效期年份不正确，请重新输入。",
    "authentication_required": "发卡行要求 3DS 验证，请在银行 App 或短信里完成验证后重试。",
    "card_not_supported": "这张卡不支持该类扣款，请换卡。",
    "currency_not_supported": "这张卡不支持当前币种，请联系银行开通或换卡。",
    "transaction_not_allowed": "发卡行不允许这类交易，请联系银行或换卡。",
    "pickup_card": "发卡行要求不再使用该卡，请换卡。",
    "fraudulent": "发卡行判定为风险交易，请联系银行确认后再试。",
}


def public_checkout_id(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith("http"):
        text = text.rstrip("/").split("/")[-1]
    return text.split("?")[0].split("#")[0]


def stripe_checkout_id(value: str) -> str:
    match = _CS_ID_RE.search(str(value or ""))
    return match.group(0) if match else ""


def openai_internal_checkout_id(value: str) -> str:
    match = _OAICS_ID_RE.search(str(value or ""))
    return match.group(0) if match else ""


def processor_from_checkout_url(url: str) -> str:
    parts = [part for part in str(url or "").split("/") if part]
    if "checkout" not in parts:
        return ""
    index = parts.index("checkout")
    if index + 1 >= len(parts):
        return ""
    candidate = parts[index + 1]
    if candidate in {"verify", ""} or candidate.startswith("oaics_"):
        return ""
    return candidate


def intent_id_from_secret(secret: str) -> str:
    text = str(secret or "").strip()
    if "_secret_" not in text:
        return ""
    prefix = text.split("_secret_", 1)[0]
    return prefix if prefix.startswith(("pi_", "seti_")) else ""


def raw_json_text_of_response(response: Any) -> str | None:
    """Return raw HTTP JSON text when available so Rust parses without Python dict allocation."""
    raw_text = getattr(response, "text", None)
    if isinstance(raw_text, str) and (raw_text or type(response).__module__.startswith("curl_cffi")):
        return raw_text
    return None


def raw_confirm_may_be_blocked(raw_text: str) -> bool:
    """Fast pre-filter before skipping Python dict decoding on ``checkout/confirm``."""
    lowered = raw_text.lower()
    return any(marker in lowered for marker in _CONFIRM_BLOCKED)


def checkout_confirm_blocked(payload: Mapping[str, Any]) -> bool:
    status = str(payload.get("status") or payload.get("result") or "").strip().lower()
    return status in _CONFIRM_BLOCKED


def checkout_confirm_message(payload: Mapping[str, Any]) -> str:
    for key in ("message", "detail", "reason", "error"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip() and value.strip().lower() not in _CONFIRM_BLOCKED:
            return value.strip()
        if isinstance(value, Mapping):
            nested = value.get("message") or value.get("code") or value.get("reason")
            if nested:
                return str(nested)
    return ""


def _intent_object(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    for key in ("payment_intent", "setup_intent"):
        value = payload.get(key)
        if isinstance(value, dict) and (value.get("id") or value.get("client_secret") or value.get("status")):
            return value
    for holder_key in ("submission_attempt", "elements_session"):
        holder = payload.get(holder_key)
        if isinstance(holder, dict):
            nested = _intent_object(holder)
            if nested:
                return nested
    return {}


def payment_intent_from_confirm(payload: Mapping[str, Any] | str, *, raw_json: bool = False) -> tuple[str, str, str]:
    if raw_json and isinstance(payload, str):
        if _NATIVE_PAYMENT_INTENT_FROM_CONFIRM is not None:
            try:
                return _NATIVE_PAYMENT_INTENT_FROM_CONFIRM(payload)
            except TypeError:
                return "", "", ""
        try:
            decoded = json.loads(payload)
        except ValueError:
            decoded = {}
        payload = decoded if isinstance(decoded, Mapping) else {}
    if not isinstance(payload, Mapping):
        return "", "", ""
    if _NATIVE_PAYMENT_INTENT_FROM_CONFIRM is not None:
        raw_payload = dict(payload) if not isinstance(payload, dict) else payload
        try:
            return _NATIVE_PAYMENT_INTENT_FROM_CONFIRM(raw_payload)
        except TypeError:
            pass
    nested = _intent_object(dict(payload) if not isinstance(payload, dict) else payload)
    secret = str(payload.get("client_secret") or nested.get("client_secret") or "")
    intent_id = str(nested.get("id") or "")
    raw = payload.get("payment_intent")
    if not intent_id and isinstance(raw, str) and raw.startswith(("pi_", "seti_")):
        intent_id = raw
    if intent_id.startswith("cs_"):
        intent_id = ""
    intent_id = intent_id or intent_id_from_secret(secret)
    return_url = str(payload.get("confirm_return_url") or payload.get("return_url") or "")
    return intent_id, secret, return_url


def submission_state(payload: Mapping[str, Any]) -> str:
    attempt = payload.get("submission_attempt")
    if not isinstance(attempt, Mapping):
        return ""
    return str(attempt.get("state") or attempt.get("status") or "").strip().lower()


def nested_intent_status(payload: Mapping[str, Any]) -> str:
    nested = _intent_object(dict(payload) if not isinstance(payload, dict) else payload)
    return str(nested.get("status") or "").strip().lower()


def payment_page_settled(payload: Mapping[str, Any]) -> bool:
    status = str(payload.get("status") or payload.get("payment_object_status") or "").strip().lower()
    state = submission_state(payload)
    pi_status = nested_intent_status(payload)
    if status in {"complete", "completed", "expired", "succeeded", "requires_action"}:
        return True
    if state in {"succeeded", "complete", "completed", "failed", "declined", "canceled", "cancelled"}:
        return True
    return pi_status in {
        "succeeded",
        "processing",
        "requires_action",
        "requires_payment_method",
        "canceled",
        "cancelled",
    }


def _failure_parts(source: Any) -> list[str]:
    if isinstance(source, str):
        return [source.strip()] if source.strip() else []
    if not isinstance(source, dict):
        return []
    parts: list[str] = []
    for key in _FAILURE_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            parts.append(f"{key}={value.strip()}")
    return parts


def submission_failure_detail(payload: Any) -> str:
    """Extract deduplicated failure reasons from nested Stripe confirm/poll payloads."""
    if not isinstance(payload, dict):
        return ""
    raw_attempt: object = payload.get("submission_attempt")
    attempt: dict[str, Any] = raw_attempt if isinstance(raw_attempt, dict) else {}
    nested = _intent_object(payload)
    sources = (
        attempt.get("error"),
        attempt.get("last_error"),
        attempt.get("failure"),
        attempt,
        payload.get("last_payment_error"),
        nested.get("last_payment_error"),
        payload.get("error"),
    )
    seen: list[str] = []
    for source in sources:
        for part in _failure_parts(source):
            if part not in seen:
                seen.append(part)
    return "; ".join(seen[:6])


def decline_message(detail: Any) -> str:
    """Map a Stripe decline code to operator-friendly Chinese advice while preserving the code."""
    code = str(detail or "").strip()
    advice = _DECLINE_ADVICE.get(code.lower())
    return f"发卡行拒绝: {code}。{advice}" if advice else f"发卡行拒绝: {code}"


_UNKNOWN_CONFIRM_CODES = frozenset({"payment_outcome_unknown", "stripe_transport_error"})
_GATEWAY_UNKNOWN_HTTP = frozenset({408, 500, 502, 503, 504})


def _absorb_error_fields(out: dict[str, Any], err: Any, *, overwrite: bool) -> None:
    """Copy one Stripe error object into ``out`` (first-wins unless ``overwrite``)."""
    if not isinstance(err, dict):
        return
    for key in ("code", "decline_code", "message"):
        value = err.get(key)
        text = str(value or "")
        if key == "message":
            text = text[:200]
        if text:
            if overwrite:
                out[key] = text or out[key]
            else:
                out[key] = out[key] or text
    if err.get("charge"):
        out["charge_id"] = str(err["charge"]) if overwrite else out["charge_id"] or str(err["charge"])
    payment_method = err.get("payment_method")
    if isinstance(payment_method, dict) and payment_method.get("id"):
        pm_id = str(payment_method["id"])
        out["payment_method_id"] = pm_id if overwrite else out["payment_method_id"] or pm_id


def _absorb_intent(out: dict[str, Any], sub: dict[str, Any]) -> None:
    """One ``payment_intent`` / ``setup_intent`` object: status, next_action, error."""
    if sub.get("status"):
        out["intent_status"] = str(sub["status"])
    next_action = sub.get("next_action")
    if isinstance(next_action, dict) and not out["challenge_type"]:
        sdk = next_action.get("use_stripe_sdk")
        if isinstance(sdk, dict) and sdk.get("type"):
            out["challenge_type"] = str(sdk["type"])
        elif next_action.get("type"):
            out["challenge_type"] = str(next_action["type"])
    intent_err = sub.get("last_payment_error") or sub.get("last_setup_error")
    if isinstance(intent_err, dict):
        # An intent-level error replaces whatever an earlier object had recorded.
        _absorb_error_fields(out, intent_err, overwrite=True)


def _scan_stripe_payload(out: dict[str, Any], obj: Any) -> None:
    """Fold one confirm/poll object into the running outcome dict."""
    if not isinstance(obj, dict):
        return
    _absorb_error_fields(out, obj.get("last_payment_error") or obj.get("last_setup_error"), overwrite=False)
    if obj.get("status") and not out["intent_status"]:
        out["intent_status"] = str(obj["status"])
    for holder in ("payment_intent", "setup_intent"):
        sub = obj.get(holder)
        if isinstance(sub, dict):
            _absorb_intent(out, sub)
    _absorb_error_fields(out, obj.get("error"), overwrite=False)


def _classify_stripe_state(
    out: dict[str, Any],
    *,
    confirm_http: int,
    poll_state: str,
    payment_status: str,
    has_error: bool,
) -> str:
    """The decision table behind ``classify_stripe_outcome``'s ``state``."""
    status = out["intent_status"].lower()
    err_code = out["code"].lower()
    gateway_unknown = not out["decline_code"] and (
        confirm_http in _GATEWAY_UNKNOWN_HTTP or err_code.startswith("stripe_http_5") or err_code == "stripe_http_408"
    )
    if (
        status in {"succeeded", "requires_capture"}
        or poll_state == "succeeded"
        or (
            not has_error
            and confirm_http < 400
            and (status in {"complete", "completed"} or payment_status in {"paid", "no_payment_required"})
        )
    ):
        return "paid"
    if err_code in _UNKNOWN_CONFIRM_CODES or gateway_unknown:
        return "unknown"
    if "captcha" in out["message"].lower():
        return "challenge_required"
    if out["decline_code"]:
        return "card_declined"
    if (
        err_code == "checkout_confirm_error"
        or confirm_http in {400, 429}
        or err_code in {"stripe_http_400", "stripe_http_429"}
    ):
        return "confirm_error"
    if out["code"]:
        # ``confirm_http == 0`` means the request never got an HTTP answer (a
        # local or quote-stage failure); that cannot be evidence of a decline,
        # so it is a confirm_error, not ``card_declined`` (2026-12-28 scan P3).
        return "confirm_error" if confirm_http == 0 else "card_declined"
    if status == "requires_action":
        return "challenge_required"
    if poll_state in {"failed", "canceled", "expired"}:
        return "card_declined"
    if status in {"processing", "pending"} or poll_state == "processing":
        return "pending"
    return "unknown"


def classify_stripe_outcome(confirm: Any, poll: Any = None) -> dict[str, Any]:
    """Classify a Stripe Hosted/Custom Checkout confirm + optional poll response."""
    out: dict[str, Any] = {
        "state": "unknown",
        "code": "",
        "decline_code": "",
        "message": "",
        "intent_status": "",
        "charge_id": "",
        "payment_method_id": "",
        "challenge_type": "",
    }
    confirm_dict = confirm if isinstance(confirm, dict) else {}
    poll_dict = poll if isinstance(poll, dict) else {}
    confirm_body = confirm_dict.get("body") if "body" in confirm_dict else confirm_dict
    body_dict = confirm_body if isinstance(confirm_body, dict) else {}
    _scan_stripe_payload(out, body_dict)
    _scan_stripe_payload(out, poll_dict)
    raw_http = confirm_dict.get("status")
    confirm_http = raw_http if isinstance(raw_http, int) and not isinstance(raw_http, bool) else 0
    out["state"] = _classify_stripe_state(
        out,
        confirm_http=confirm_http,
        poll_state=str(poll_dict.get("state") or poll_dict.get("payment_object_status") or "").lower(),
        payment_status=str(poll_dict.get("payment_status") or body_dict.get("payment_status") or "").lower(),
        has_error=bool(out["decline_code"] or out["code"]),
    )
    return out
