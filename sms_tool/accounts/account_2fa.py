"""2FA (TOTP) auto-enrollment for freshly registered ChatGPT accounts.

Ported & adapted from gpt-free-register (core/account_export.py).

Flow (7 steps, all protocol-level):
  1. Re-auth (reauth=password via email OTP)
  2. Exchange fresh accessToken with updated pwd_auth_time
  3. Enroll TOTP on /backend-api/accounts/mfa/enroll
  4. Activate enrollment with TOTP code
  5. Persist totp_secret into accounts table

Uses the SAME BrowserSession/cookie-jar as registration (same UA, same IP, same
device_id) — avoiding association signals.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.parse
import uuid
from typing import Any

from ..kernel.native_loader import load_native_module
from ..transport import endpoints
from ..transport.auth_headers import (
    auth_impersonate,
    chatgpt_headers,
    nextauth_headers,
    openai_auth_headers,
)
from ..transport.http_client import request_with_retry

logger = logging.getLogger(__name__)
_NATIVE_ACCOUNT_2FA_REAUTH = load_native_module(
    "sms-accounts-rs", "sms_accounts_rs.account_2fa_reauth", "RUST_ANYTHING_UNIT_ACCOUNT_2FA_REAUTH"
)
_NATIVE_NEEDS_REAUTH = (
    getattr(_NATIVE_ACCOUNT_2FA_REAUTH, "_needs_reauth", None) if _NATIVE_ACCOUNT_2FA_REAUTH is not None else None
)


def _impersonate() -> str:
    return auth_impersonate() or "chrome146"


def _mfa_chatgpt_headers(
    access_token: str,
    did: str,
    base_headers: dict | None,
    *,
    include_content_type: bool = False,
) -> dict[str, str]:
    """Build ChatGPT backend headers with GeoIP/account-matched ``oai-language``."""
    headers = chatgpt_headers(did, referer=endpoints.CHATGPT_ORIGIN, include_trace=False)
    for key, value in (base_headers or {}).items():
        if value is None:
            continue
        if str(key).strip().lower() not in {"oai-language", "oai-device-id", "authorization", "content-type"}:
            headers.setdefault(str(key), str(value))
    headers["Authorization"] = f"Bearer {access_token}"
    if did:
        headers["oai-device-id"] = did
    headers["Referer"] = endpoints.CHATGPT_ORIGIN
    if include_content_type:
        headers["Content-Type"] = "application/json"
    return headers


def _trigger_password_reauth(session, csrf_token: str, email: str, did: str, base_headers: dict) -> str:
    """POST chatgpt.com/api/auth/signin/openai?reauth=password → triggers email OTP dispatch."""
    chat_base = endpoints.CHATGPT_BASE
    query = {
        "connection": "password",
        "login_hint": email,
        "reauth": "password",
        "max_age": "0",
        "ext-oai-did": did,
    }
    url = f"{chat_base}/api/auth/signin/openai?{urllib.parse.urlencode(query)}"
    headers = {
        **(base_headers or {}),
        **nextauth_headers(
            did,
            referer=f"{chat_base}/",
            origin=chat_base,
            extra={"content-type": "application/x-www-form-urlencoded"},
        ),
    }
    body = urllib.parse.urlencode(
        {
            "callbackUrl": chat_base + "/?action=enable&factor=totp",
            "csrfToken": csrf_token,
            "json": "true",
        }
    )
    r = request_with_retry(
        session, "post", url, headers=headers, data=body, impersonate=_impersonate(), label="2FA reauth signin"
    )
    r.raise_for_status()
    data = r.json()
    auth_url = data.get("url")
    if not auth_url:
        raise RuntimeError(f"reauth signin/openai no url: {r.text[:300]}")
    return auth_url


def _follow_reauth_authorize(session, auth_url: str, base_headers: dict) -> None:
    headers = dict(base_headers)
    headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    headers["Referer"] = endpoints.CHATGPT_ORIGIN
    headers["sec-fetch-mode"] = "navigate"
    headers["sec-fetch-dest"] = "document"
    r = request_with_retry(
        session,
        "get",
        auth_url,
        headers=headers,
        allow_redirects=True,
        impersonate=_impersonate(),
        label="2FA reauth authorize",
    )
    r.raise_for_status()


def _fetch_csrf_token(session, base_headers: dict) -> str:
    url = endpoints.CHATGPT_BASE + "/api/auth/csrf"
    headers = {**(base_headers or {}), **nextauth_headers(referer=endpoints.CHATGPT_ORIGIN, accept="application/json")}
    r = request_with_retry(session, "get", url, headers=headers, impersonate=_impersonate(), label="2FA csrf")
    r.raise_for_status()
    return r.json()["csrfToken"]


def _validate_email_otp(session, code: str, base_headers: dict) -> str:
    """POST auth.openai.com/api/accounts/email-otp/validate → continue_url"""
    url = endpoints.AUTH_BASE + "/api/accounts/email-otp/validate"
    cleaned_base = {
        k: v
        for k, v in (base_headers or {}).items()
        if str(k).strip().lower() not in {"oai-device-id", "oai-session-id"}
    }
    headers = {
        **cleaned_base,
        **openai_auth_headers(
            referer=endpoints.AUTH_BASE + "/email-verification",
            origin=endpoints.AUTH_BASE,
            flow_invocation_id=str(uuid.uuid4()),
            extra={"content-type": "application/json"},
        ),
    }
    body = json.dumps({"code": code})
    r = request_with_retry(
        session, "post", url, headers=headers, data=body, impersonate=_impersonate(), label="2FA email otp validate"
    )
    r.raise_for_status()
    data = r.json()
    continue_url = data.get("continue_url")
    if not continue_url:
        raise RuntimeError(f"email-otp validate no continue_url: {data}")
    return continue_url


def _exchange_token_after_reauth(session, continue_url: str, base_headers: dict) -> str:
    """Follow continue_url → refresh session token → fetch new accessToken."""
    headers = dict(base_headers)
    headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    headers["Referer"] = endpoints.AUTH_BASE + "/email-verification"
    headers["sec-fetch-mode"] = "navigate"
    headers["sec-fetch-dest"] = "document"
    request_with_retry(
        session,
        "get",
        continue_url,
        headers=headers,
        allow_redirects=True,
        impersonate=_impersonate(),
        label="2FA reauth continue",
    )

    # Fetch fresh session
    chat_base = endpoints.CHATGPT_BASE
    url = f"{chat_base}/api/auth/session"
    headers2 = {**(base_headers or {}), **nextauth_headers(referer=f"{chat_base}/", accept="application/json")}
    r = request_with_retry(session, "get", url, headers=headers2, impersonate=_impersonate(), label="2FA auth session")
    r.raise_for_status()
    data = r.json()
    access_token = data.get("accessToken")
    if not access_token:
        raise RuntimeError(f"no accessToken after reauth exchange: {data}")
    return access_token


def _enroll_totp(session, access_token: str, did: str, base_headers: dict) -> tuple[str, str]:
    """POST /backend-api/accounts/mfa/enroll → {secret, session_id}"""
    url = endpoints.CHATGPT_BASE + "/backend-api/accounts/mfa/enroll"
    headers = _mfa_chatgpt_headers(access_token, did, base_headers, include_content_type=True)
    r = request_with_retry(
        session,
        "post",
        url,
        headers=headers,
        json={"factor_type": "totp"},
        impersonate=_impersonate(),
        label="2FA mfa enroll",
    )
    if r.status_code != 200:
        raise RuntimeError(f"mfa enroll HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    secret = data.get("secret")
    session_id = data.get("session_id")
    if not secret or not session_id:
        raise RuntimeError(f"mfa enroll missing fields: {data}")
    return secret, session_id


def _activate_totp(session, access_token: str, did: str, secret: str, session_id: str, base_headers: dict) -> None:
    """POST /backend-api/accounts/mfa/user/activate_enrollment with current TOTP code."""
    try:
        import pyotp
    except ImportError as e:
        raise ImportError("pyotp is required for TOTP activation. Install: pip install pyotp") from e

    url = endpoints.CHATGPT_BASE + "/backend-api/accounts/mfa/user/activate_enrollment"
    headers = _mfa_chatgpt_headers(access_token, did, base_headers, include_content_type=True)
    # PyOTP 2.12+ ships py.typed without listing TOTP in __all__; lookup via
    # getattr keeps pyright clean and preserves patch("pyotp.TOTP") test seams.
    totp_code = getattr(pyotp, "TOTP")(secret).now()
    r = request_with_retry(
        session,
        "post",
        url,
        headers=headers,
        json={"code": totp_code, "factor_type": "totp", "session_id": session_id},
        impersonate=_impersonate(),
        label="2FA mfa activate",
    )
    if r.status_code != 200:
        raise RuntimeError(f"mfa activate HTTP {r.status_code}: {r.text[:300]}")
    data = r.json()
    if not data.get("success"):
        raise RuntimeError(f"mfa activate failed: {data}")


def _mfa_info(session, access_token: str, did: str, base_headers: dict) -> dict[str, Any] | None:
    """Return the account MFA state, when the endpoint is available."""
    url = endpoints.CHATGPT_BASE + "/backend-api/accounts/mfa_info"
    headers = _mfa_chatgpt_headers(access_token, did, base_headers, include_content_type=False)
    try:
        response = request_with_retry(
            session, "get", url, headers=headers, impersonate=_impersonate(), label="2FA mfa info"
        )
    except Exception:
        return None
    if response.status_code != 200:
        return None
    try:
        data = response.json()
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _totp_already_enabled(info: dict[str, Any] | None) -> bool:
    if not info:
        return False
    if info.get("mfa_enabled") is True:
        factors = info.get("factors")
        if not isinstance(factors, dict) or factors.get("totp"):
            return True
    factors = info.get("factors")
    return isinstance(factors, dict) and bool(factors.get("totp"))


def _needs_reauth(error: BaseException) -> bool:
    if _NATIVE_NEEDS_REAUTH is not None:
        return _NATIVE_NEEDS_REAUTH(error if error is None or isinstance(error, str) else str(error))
    text = str(error or "").lower()
    return any(
        token in text
        for token in (
            "recent_auth_required",
            "reauth",
            "login_challenge",
            "mfa enroll http 401",
            "mfa enroll http 403",
        )
    )


def _enroll_and_activate_inline(
    session,
    access_token: str,
    did: str,
    base_headers: dict,
    *,
    skip_mfa_info_probes: bool = False,
) -> dict[str, Any]:
    """Try enrollment in the freshly authenticated registration session."""
    if not skip_mfa_info_probes:
        info = _mfa_info(session, access_token, did, base_headers)
        if _totp_already_enabled(info):
            return {"ok": True, "already_enrolled": True, "access_token": access_token}
    secret, session_id = _enroll_totp(session, access_token, did, base_headers)
    _activate_totp(session, access_token, did, secret, session_id, base_headers)
    if skip_mfa_info_probes:
        return {
            "ok": True,
            "totp_secret": secret,
            "access_token": access_token,
            "mfa_enabled": True,
        }
    verified = _mfa_info(session, access_token, did, base_headers)
    return {
        "ok": True,
        "totp_secret": secret,
        "access_token": access_token,
        "mfa_enabled": bool(verified and verified.get("mfa_enabled")),
    }


def setup_totp_2fa(
    session,
    email: str,
    access_token: str,
    did: str,
    base_headers: dict,
    poll_otp_fn,
    excluded_otps: Any = None,
    reauth_login_fn=None,
    *,
    skip_mfa_info_probes: bool = False,
) -> dict[str, Any]:
    """Run full 2FA enrollment. Returns result dict with totp_secret on success.

    Args:
        session:  active requests.Session (cookie jar from registration)
        email:    account email
        access_token:  fresh account access token
        did:      device id (oai-did)
        base_headers:  headers template for chatgpt.com
        poll_otp_fn(email, issued_after_unix, timeout, excluded_otps) -> OTP str
            Callback to poll email OTP. Re-uses existing mailbox polling.

    Returns:
        {"ok": True, "totp_secret": "JBSWY3DPEHPK3PXP", ...}
        or
        {"ok": False, "error": "..."}
    """
    try:
        import pyotp  # noqa: F401 — early import for clear error message
    except ImportError as e:
        return {"ok": False, "error": "pyotp_missing", "detail": str(e)}

    result: dict[str, Any] = {"ok": False, "factor": "totp", "email": email}

    try:
        logger.info("=" * 60)
        logger.info(f"[2FA] Starting TOTP enrollment for {email}")
        logger.info("=" * 60)

        # Prefer the registration session.  It has just completed email
        # verification and normally satisfies the recent-auth requirement.
        try:
            inline_result = _enroll_and_activate_inline(
                session,
                access_token,
                did,
                base_headers,
                skip_mfa_info_probes=skip_mfa_info_probes,
            )
            if inline_result.get("ok"):
                result.update(inline_result)
                return result
        except Exception as inline_error:
            if not _needs_reauth(inline_error):
                raise
            logger.info("[2FA] Inline enrollment requires re-auth; using email OTP fallback")

        # Prefer the registration module's proven existing-account login flow.
        # It keeps the same session/device and handles current Auth0 redirects;
        # the legacy reauth=password endpoint now commonly returns HTTP 500.
        if reauth_login_fn is not None:
            logger.info("[2FA] Re-authenticating with existing-account email OTP flow...")
            refreshed = reauth_login_fn()
            if isinstance(refreshed, dict):
                refreshed_token = str(refreshed.get("access_token") or "").strip()
            else:
                refreshed_token = str(refreshed or "").strip()
            if not refreshed_token:
                raise RuntimeError("reauth_login_missing_access_token")
            access_token = refreshed_token
            secret, session_id = _enroll_totp(session, access_token, did, base_headers)
            _activate_totp(session, access_token, did, secret, session_id, base_headers)
            verified = _mfa_info(session, access_token, did, base_headers)
            result.update(
                {
                    "ok": True,
                    "totp_secret": secret,
                    "access_token": access_token,
                    "mfa_enabled": bool(verified and verified.get("mfa_enabled")),
                }
            )
            return result

        # --- Step 1: Legacy password reauth trigger ---
        logger.info("[2FA] Triggering password reauth...")
        reauth_otp_after_ts = time.time()
        csrf_token = _fetch_csrf_token(session, base_headers)
        time.sleep(1)
        auth_url = _trigger_password_reauth(session, csrf_token, email, did, base_headers)
        time.sleep(1)

        # --- Step 2: Follow authorize URL (triggers OTP email) ---
        logger.info("[2FA] Following auth URL (triggers re-auth OTP email)...")
        _follow_reauth_authorize(session, auth_url, base_headers)
        time.sleep(2)

        # --- Step 3: Poll OTP ---
        logger.info("[2FA] Polling re-auth OTP from mailbox...")
        otp_code = poll_otp_fn(
            email,
            issued_after_unix=reauth_otp_after_ts,
            timeout=120,
            excluded_otps=excluded_otps,
        )
        if not otp_code:
            raise RuntimeError("reauth_otp_poll_timeout")
        logger.info("[2FA] Re-auth OTP received")

        # --- Step 4: Validate OTP → continue_url ---
        logger.info("[2FA] Validating email OTP...")
        continue_url = _validate_email_otp(session, otp_code, base_headers)
        time.sleep(0.5)

        # --- Step 5: Exchange for fresh token ---
        logger.info("[2FA] Exchanging token after reauth...")
        access_token = _exchange_token_after_reauth(session, continue_url, base_headers)
        time.sleep(0.5)

        # --- Step 6: Enroll TOTP ---
        logger.info("[2FA] Enrolling TOTP...")
        secret, session_id = _enroll_totp(session, access_token, did, base_headers)
        time.sleep(0.5)

        # --- Step 7: Activate ---
        logger.info("[2FA] Activating TOTP enrollment...")
        _activate_totp(session, access_token, did, secret, session_id, base_headers)
        time.sleep(0.3)

        logger.info("=" * 60)
        logger.info(f"[2FA] ✅ TOTP enrolled successfully for {email}")
        logger.info("=" * 60)

        result["ok"] = True
        result["totp_secret"] = secret
        result["access_token"] = access_token  # return the refreshed token
    except Exception as e:
        logger.error(f"[2FA] ❌ Failed: {e}")
        result["error"] = str(e)
    return result
