"""Session JSON builder — assembles the final saved session file from a registration result dict.

Responsibility: take the raw registration result dict (as produced by
``registration.run_email``) and normalize it into the canonical session JSON
shape consumed by the rest of the toolchain (CPA import, quota refresh, etc.).
"""

import time
from ..kernel import cookie_header as cookie_header_owner
from ..kernel.native_loader import load_native_module

_NATIVE_SESSION_BUILDER = load_native_module(
    "sms-accounts-rs", "sms_accounts_rs.session_builder", "RUST_ANYTHING_UNIT_SESSION_BUILDER"
)
_NATIVE_SESSION_TOKEN_FROM_COOKIE_HEADER = getattr(_NATIVE_SESSION_BUILDER, "_session_token_from_cookie_header", None)


def _extract_nested(data, *keys):
    """Walk a dict by string keys, returning the leaf as a string (or '')."""
    current = data
    for key in keys:
        if not isinstance(current, dict):
            return ""
        current = current.get(key)
    return current if isinstance(current, str) else ""


_SESSION_COOKIE_PREFIXES = cookie_header_owner.SESSION_COOKIE_PREFIXES


def _session_token_from_cookie_header(cookie_header):
    """Rebuild the NextAuth session token from a ``Cookie`` header.

    The server splits a long session token into ``<name>.0``, ``<name>.1`` ...
    chunks.  A protocol registration keeps them only inside ``cookie_header``
    (the ``/api/auth/session`` body does not always echo ``sessionToken``), so
    without this the stored ``session_token`` column was empty for every
    chunked cookie.  The Rust unit is the fast path; the pure-Python owner is
    :mod:`sms_tool.kernel.cookie_header`.
    """
    if _NATIVE_SESSION_TOKEN_FROM_COOKIE_HEADER is not None and isinstance(cookie_header, str):
        return _NATIVE_SESSION_TOKEN_FROM_COOKIE_HEADER(cookie_header)
    return cookie_header_owner.session_token_from_cookie(cookie_header)


_UNUSED_AUTH_SESSION_KEYS = ("marketingEligibility",)


def compact_auth_session(auth_session):
    """Return ``auth_session`` without large unused OpenAI payload blobs."""
    if not isinstance(auth_session, dict):
        return auth_session
    if not any(key in auth_session for key in _UNUSED_AUTH_SESSION_KEYS):
        return auth_session
    return {k: v for k, v in auth_session.items() if k not in _UNUSED_AUTH_SESSION_KEYS}


def _build_purchase_summary(mailbox):
    purchase = {
        "source": mailbox.get("source", ""),
        "provider": mailbox.get("provider", ""),
        "email": mailbox.get("email", ""),
        "purchase_id": mailbox.get("purchase_id", ""),
        "project_name": mailbox.get("project_name", ""),
        "price": mailbox.get("price", ""),
        "total_cost": mailbox.get("purchase_total_cost", ""),
        "balance_after": mailbox.get("balance_after", ""),
    }
    return {key: value for key, value in purchase.items() if value}


def _attach_prefetched_accounts_check(built, data, response):
    at_probe = response.get("access_token_probe") if isinstance(response, dict) else None
    prefetched = data.get("prefetched_accounts_check") or (
        at_probe.get("accounts_check") if isinstance(at_probe, dict) else None
    )
    if isinstance(prefetched, dict) and isinstance(prefetched.get("body"), dict):
        built["prefetched_accounts_check"] = prefetched
    return built


def _first_value(*values):
    """First truthy value in the priority chain (the ``or``-chain helper)."""
    for value in values:
        if value:
            return value
    return None


def _resolve_session_tokens(data, response, auth_session, mailbox):
    """Resolve the family of tokens from data -> response -> nested -> auth_session."""
    session_token = _first_value(
        data.get("session_token"),
        response.get("session_token"),
        response.get("sessionToken"),
        _extract_nested(response, "session", "session_token"),
        auth_session.get("sessionToken"),
        auth_session.get("session_token"),
        _session_token_from_cookie_header(data.get("cookie_header") or response.get("cookie_header")),
    )
    access_token = _first_value(
        data.get("access_token"),
        response.get("access_token"),
        response.get("accessToken"),
        _extract_nested(response, "session", "access_token"),
        auth_session.get("accessToken"),
        auth_session.get("access_token"),
    )
    id_token = _first_value(
        data.get("id_token"),
        data.get("idToken"),
        auth_session.get("idToken"),
        auth_session.get("id_token"),
        _extract_nested(auth_session, "session", "id_token"),
        _extract_nested(auth_session, "session", "idToken"),
    )
    refresh_token = _first_value(
        data.get("refresh_token"),
        response.get("refresh_token"),
        response.get("refreshToken"),
        mailbox.get("refresh_token"),
    )
    oauth_refresh_token = _first_value(
        data.get("oauth_refresh_token"),
        auth_session.get("refreshToken"),
        auth_session.get("refresh_token"),
        _extract_nested(auth_session, "session", "refresh_token"),
        _extract_nested(auth_session, "session", "refreshToken"),
    )
    return {
        "session_token": session_token or "",
        "access_token": access_token or "",
        "id_token": id_token or "",
        "refresh_token": refresh_token or "",
        "oauth_refresh_token": oauth_refresh_token or "",
    }


def _derive_paypal_metadata(data, paypal):
    """PayPal status / payment method derived from the paypal result block."""
    ok = bool(paypal.get("ok"))
    qr = paypal.get("qr_path") or paypal.get("qr_data")
    paypal_status = _first_value(
        data.get("paypal_status"),
        paypal.get("paypal_status"),
        "qr_ready" if ok and qr else "",
        paypal.get("status"),
        "pm_created" if ok and str(paypal.get("pm_id") or "").startswith("pm_") else "",
        "link_ready" if paypal.get("url") else "",
    )
    payment_method = _first_value(
        data.get("payment_method"),
        paypal.get("payment_method"),
        paypal.get("method"),
        "paypal" if (paypal.get("url") or paypal.get("pm_id")) else "",
    )
    return paypal_status or "", payment_method or ""


def _mailbox_block(mailbox):
    """The stored mailbox credential block (empty when no mailbox was recorded)."""
    if not mailbox:
        return {}
    return {
        "email": mailbox.get("email", ""),
        "password": mailbox.get("password", ""),
        "refresh_token": mailbox.get("refresh_token", ""),
        "access_token": mailbox.get("access_token", ""),
        "source": mailbox.get("source", ""),
        "provider": mailbox.get("provider", ""),
        "order_no": mailbox.get("order_no", ""),
        "token": mailbox.get("token", ""),
        "purchase_id": mailbox.get("purchase_id", ""),
        "project_name": mailbox.get("project_name", ""),
        "price": mailbox.get("price", ""),
        "purchase_total_cost": mailbox.get("purchase_total_cost", ""),
        "balance_after": mailbox.get("balance_after", ""),
    }


def build_session_file(data):
    """Build the canonical session-file dict from a registration result.

    ``data`` is the dict returned by ``registration.run_email`` (or its phone
    equivalents).  Keys that may live at several levels (``access_token``,
    ``refresh_token``, …) are resolved against a priority chain so callers
    don't have to normalise beforehand.
    """
    mailbox = data.get("mailbox") or {}
    response = data.get("response") or {}
    auth_session = data.get("auth_session") or response.get("auth_session") or {}
    paypal = data.get("paypal") or {}

    tokens = _resolve_session_tokens(data, response, auth_session, mailbox)
    access_token = tokens["access_token"]
    oauth_refresh_token = tokens["oauth_refresh_token"]
    refresh_token = tokens["refresh_token"]
    paypal_status, payment_method = _derive_paypal_metadata(data, paypal)
    refresh_token_status = data.get("refresh_token_status") or (
        "oauth_present" if oauth_refresh_token else ("legacy_present" if refresh_token else "no_rt")
    )

    purchase = _build_purchase_summary(mailbox)
    return _attach_prefetched_accounts_check(
        {
            "email": data.get("email") or mailbox.get("email") or "",
            "success": bool(data.get("success")) if "success" in data else bool(access_token),
            "status": data.get("status") or ("registered" if access_token else "pending"),
            "registration_state": data.get("registration_state") or ("active" if access_token else "failed"),
            "phone": data.get("phone", ""),
            "password": data.get("password", ""),
            "session_token": tokens["session_token"],
            "access_token": access_token,
            "id_token": tokens["id_token"],
            "refresh_token": refresh_token,
            "device_id": data.get("device_id") or response.get("device_id") or "",
            "identity_context": data.get("identity_context") or {},
            "auth_session_logging_id": data.get("auth_session_logging_id") or "",
            "cookie_header": data.get("cookie_header") or response.get("cookie_header") or "",
            "auth_session": compact_auth_session(auth_session),
            "paypal": paypal,
            "payment_method": payment_method,
            "paypal_status": paypal_status,
            "registration_mode": data.get("registration_mode", ""),
            "registration_driver": data.get("registration_driver", ""),
            # Both registration paths emit these on the result contract
            # (registration_result.build_registration_result); dropping them here
            # made every stored account default to register_method/session_type
            # "unknown" in accounts.sqlite3.
            "register_method": data.get("register_method", ""),
            "session_type": data.get("session_type", ""),
            "plan_type": data.get("plan_type", ""),
            "proxy_audit": data.get("proxy_audit") or {},
            "oauth_refresh_token": oauth_refresh_token,
            "refresh_token_status": refresh_token_status,
            "quota_status": data.get("quota_status", ""),
            "quota": data.get("quota") or {},
            "registration_success_basis": data.get("registration_success_basis", ""),
            "registration_warning": data.get("registration_warning", ""),
            "registration_country": data.get("registration_country", ""),
            "auth_fingerprint_profile": data.get("auth_fingerprint_profile", ""),
            "sentinel_version": data.get("sentinel_version", ""),
            "access_token_telemetry": data.get("access_token_telemetry") or {},
            "post_registration_ready": data.get("post_registration_ready"),
            "timing": data.get("timing") or {},
            "pipeline_timing": data.get("pipeline_timing") or {},
            "totp_secret": data.get("totp_secret", ""),
            "twofa_enrolled_at": data.get("twofa_enrolled_at", 0),
            "twofa_enroll_error": (
                data.get("twofa_enrollment", {}).get("error", "")
                if isinstance(data.get("twofa_enrollment"), dict)
                else ""
            ),
            "browser_diagnostics": data.get("browser_diagnostics") or {},
            "purchase": data.get("purchase") or purchase,
            "mailbox": _mailbox_block(mailbox),
            "created_at": int(time.time()),
        },
        data,
        response,
    )
