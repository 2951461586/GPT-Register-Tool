import logging

"""Phone-number (SMS OTP) ChatGPT registration orchestration."""

import json
import time
import uuid
from collections.abc import Mapping
from urllib.parse import quote, urlencode

from curl_cffi import requests as curl_requests

from ..transport.auth_wire import _auth_request_headers, _is_existing_login_redirect, _with_query_param
from ..transport.http_utils import json_or_raw
from ..transport.auth_headers import auth_impersonate, openai_auth_headers, select_auth_fingerprint
from ..config import current_config_data
from ..transport.http_client import request_with_retry
from ..registration.outcome import _failure_result
from ..sentinel import issue_sentinel_flow
from ..registration.sentinel_tokens import import_sentinel_cookies, sentinel_device_id
from ..utils import (
    generate_password,
    print_timings,
    random_birthdate,
    random_name,
    safe_tock,
    tick,
    timing_summary,
    tl,
    tock,
)
from ..transport import endpoints


from .pool import emit as _emit

_LOGGER = logging.getLogger(__name__)


def _provider_selection(phone_reuse_cfg: Mapping, api_key_override=None) -> tuple[str, dict, str, str]:
    """``(provider, section, api_key, endpoint)`` for the configured source.

    The provider is whatever ``phone_reuse.source`` selects, and its settings
    live under ``phone_reuse.<provider>``. This path used to read
    ``phone_reuse.smsbower`` unconditionally, so a config switched to HeroSMS or
    Grizzly still rented -- and paid for -- an SMSBower number.

    Imported lazily: :mod:`sms_tool.phone.reuse` pulls in the sms-activate
    client, while this module is itself imported by the ``registration`` shim at
    import time. The key resolution is reused rather than reimplemented, so the
    ``$ENV`` / ``YOUR_<VENDOR>_API_KEY`` indirection cannot drift between the two
    entry points.
    """
    from . import sms_providers
    from .reuse import _phone_source, _provider_api_key, _provider_cfg

    cfg = dict(phone_reuse_cfg)
    provider = _phone_source(cfg)
    section = _provider_cfg(cfg, provider)
    api_key = str(api_key_override or "").strip() or _provider_api_key(cfg, provider)
    endpoint = str(section.get("endpoint") or "").strip() or sms_providers.default_endpoint(provider)
    return provider, section, api_key, endpoint


def _select_phone_register_proxy(proxy, *, country, provider, provider_cfg) -> dict:
    try:
        from .phone_proxy import select_phone_proxy

        return select_phone_proxy(proxy, country=country, provider=provider, country_cfg=provider_cfg)
    except Exception as exc:
        return {"ok": False, "error": f"phone_proxy_select_failed:{exc}"}


def _phone_response_data(response) -> dict:
    try:
        return response.json()
    except (ValueError, TypeError):
        return {"_raw": response.text[:300]}


def _phone_auth_flow(
    session, base_headers, *, auth_base: str, chat_base: str, did: str, session_logging_id: str, phone: str
):
    tick("2-Auth flow")
    request_with_retry(
        session,
        "get",
        f"{auth_base}/create-account",
        label="Auth prime",
        headers={**base_headers, "Accept": "text/html,application/xhtml+xml"},
        impersonate=auth_impersonate(),
    )
    csrf_resp = request_with_retry(
        session,
        "get",
        f"{chat_base}/api/auth/csrf",
        label="Auth csrf",
        headers={**base_headers, "Accept": "application/json", "Referer": f"{chat_base}/"},
        impersonate=auth_impersonate(),
    )
    csrf_token = (json_or_raw(csrf_resp).get("csrfToken") or "").strip()
    # Key difference: prompt=login (not screen_hint=signup)
    signin_url = (
        f"{chat_base}/api/auth/signin/openai"
        f"?prompt=login&ext-oai-did={did}"
        f"&auth_session_logging_id={session_logging_id}"
        f"&login_hint={quote(phone, safe='')}"
    )
    signin_payload = {"csrfToken": csrf_token, "callbackUrl": f"{chat_base}/", "json": "true"}
    signin_resp = request_with_retry(
        session,
        "post",
        signin_url,
        label="Auth signin",
        data=urlencode(signin_payload),
        headers={
            **base_headers,
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": chat_base,
            "Referer": f"{chat_base}/",
        },
        impersonate=auth_impersonate(),
    )
    signin_body = json_or_raw(signin_resp, limit=1000)
    auth_session_url = signin_body.get("url") or signin_resp.headers.get("location") or signin_resp.url
    auth_session_url = _with_query_param(auth_session_url, "device_id", did)
    return request_with_retry(
        session,
        "get",
        auth_session_url,
        label="Auth authorize",
        headers={
            **base_headers,
            "Accept": "text/html,application/xhtml+xml",
            "Origin": auth_base,
            "Referer": f"{chat_base}/",
        },
        impersonate=auth_impersonate(),
    )


def _phone_user_register(
    session,
    base_headers,
    *,
    auth_base: str,
    did: str,
    phone: str,
    password: str,
    sentinel_data: dict,
    config: Mapping,
    proxy,
) -> tuple[bool, str | dict, dict]:
    tick("3-User register (phone+password)")
    username_sentinel = issue_sentinel_flow(
        flow="username_password_create",
        device_id=did,
        session=session,
        proxy=proxy,
        supplied_data=sentinel_data,
        config=config,
    )
    new_sentinel = {**dict(sentinel_data), "sentinel_token": username_sentinel.token, "oai_did": did}
    response = request_with_retry(
        session,
        "post",
        f"{auth_base}/api/accounts/user/register",
        label="User register",
        json={"password": password, "username": phone},
        headers=_auth_request_headers(
            base_headers,
            did=did,
            referer=f"{auth_base}/create-account/password",
            origin=auth_base,
            sentinel_token=username_sentinel.token,
        ),
        impersonate=auth_impersonate(),
    )
    tock()
    reg_data = _phone_response_data(response)
    _emit(_LOGGER, f"  Status: {response.status_code}")
    _emit(_LOGGER, f"  Response: {json.dumps(reg_data, ensure_ascii=False)[:300]}")
    if response.status_code != 200:
        err_msg = reg_data.get("error", {}).get("message", str(reg_data))
        return False, f"user_register: {err_msg}", new_sentinel
    return True, reg_data, new_sentinel


def _phone_validate_otp(
    session,
    base_headers,
    *,
    auth_base: str,
    did: str,
    sms_code: str,
    sentinel_token: str,
) -> tuple[bool, str, str]:
    tick("5-Validate phone OTP")
    validate_resp = request_with_retry(
        session,
        "post",
        f"{auth_base}/api/accounts/phone-otp/validate",
        label="Phone OTP validate",
        json={"code": sms_code},
        headers=_auth_request_headers(
            base_headers,
            did=did,
            referer=f"{auth_base}/phone-verification",
            origin=auth_base,
            sentinel_token=sentinel_token,
        ),
        impersonate=auth_impersonate(),
    )
    tock()
    validate_data = _phone_response_data(validate_resp)
    _emit(_LOGGER, f"  Status: {validate_resp.status_code}")
    _emit(_LOGGER, f"  Response: {json.dumps(validate_data, ensure_ascii=False)[:300]}")
    if validate_resp.status_code != 200:
        err_msg = validate_data.get("error", {}).get("message", str(validate_data))
        return False, f"phone_otp_validate: {err_msg}", ""
    continue_url = validate_data.get("continue_url") or validate_resp.headers.get("Location") or ""
    return True, "", str(continue_url)


def _phone_create_account(
    session,
    base_headers,
    sentinel_data: dict,
    *,
    auth_base: str,
    did: str,
    full_name: str,
    birthdate: str,
    continue_url: str,
    config: Mapping,
    proxy,
) -> tuple[bool, str, dict]:
    tick("6-Create account")
    create_sentinel = issue_sentinel_flow(
        flow="oauth_create_account",
        device_id=did,
        session=session,
        proxy=proxy,
        supplied_data=sentinel_data,
        config=config,
    )
    new_sentinel = {
        **dict(sentinel_data),
        "sentinel_oauth_token": create_sentinel.token,
        "sentinel_so_token": create_sentinel.so_token,
    }
    create_body: dict[str, str] = {"name": full_name, "birthdate": birthdate}
    if continue_url:
        create_body["continue_url"] = continue_url
    create_resp = request_with_retry(
        session,
        "post",
        f"{auth_base}/api/accounts/create_account",
        label="Create account",
        json=create_body,
        headers=_auth_request_headers(
            base_headers,
            did=did,
            referer=f"{auth_base}/create-account/name",
            origin=auth_base,
            sentinel_token=create_sentinel.token,
            sentinel_so_token=create_sentinel.so_token,
        ),
        impersonate=auth_impersonate(),
    )
    tock()
    create_data = _phone_response_data(create_resp)
    _emit(_LOGGER, f"  Status: {create_resp.status_code}")
    _emit(_LOGGER, f"  Response: {json.dumps(create_data, ensure_ascii=False)[:300]}")
    if create_resp.status_code != 200:
        err_msg = create_data.get("error", {}).get("message", str(create_data))
        return False, f"create_account: {err_msg}", new_sentinel
    return True, "", new_sentinel


def _phone_fetch_auth_tokens(session, base_headers, *, chat_base: str) -> tuple[str, str]:
    tick("7-Auth session")
    access_token = ""
    id_token = ""
    try:
        for attempt in range(6):
            session_resp = request_with_retry(
                session,
                "get",
                f"{chat_base}/api/auth/session",
                label=f"Auth session (attempt {attempt + 1})",
                headers={**base_headers, "Referer": f"{chat_base}/"},
                impersonate=auth_impersonate(),
            )
            session_data = json_or_raw(session_resp, limit=2000)
            access_token = session_data.get("accessToken") or session_data.get("access_token") or ""
            id_token = session_data.get("idToken") or session_data.get("id_token") or ""
            if access_token:
                break
            time.sleep(1)
    except Exception as e:
        _emit(_LOGGER, f"  Auth session error: {e}")
    tock()
    return access_token, id_token


def _phone_codex_refresh_token(session, access_token: str, did: str, proxy, phone: str) -> str:
    tick("8-Codex OAuth")
    refresh_token = ""
    try:
        from ..codex.oauth import collect_codex_oauth_tokens

        oauth_result = collect_codex_oauth_tokens(
            data={"email": phone, "access_token": access_token, "device_id": did},
            session=session,
            proxy=proxy or None,
            phone_pool=None,  # phone already verified
        )
        refresh_token = (oauth_result.get("tokens") or {}).get("refresh_token") or ""
        if refresh_token:
            _emit(_LOGGER, "[*] Refresh token obtained")
    except Exception as e:
        _emit(_LOGGER, f"  Codex OAuth error: {e}")
    tock()
    return refresh_token


def _phone_register_protocol_flow(
    session,
    base_headers,
    sms_client,
    handle,
    sentinel_data: dict,
    *,
    auth_base: str,
    chat_base: str,
    did: str,
    session_logging_id: str,
    phone: str,
    password: str,
    full_name: str,
    birthdate: str,
    config: Mapping,
    proxy,
) -> tuple[dict, dict | None]:
    """Run auth → register → SMS OTP → validate → create; return ``(sentinel, failure)``."""
    try:
        r = _phone_auth_flow(
            session,
            base_headers,
            auth_base=auth_base,
            chat_base=chat_base,
            did=did,
            session_logging_id=session_logging_id,
            phone=phone,
        )
        tock()
        redirect_path = r.url.split("auth.openai.com")[-1]
        _emit(_LOGGER, f"  Redirect: {redirect_path}")
        if _is_existing_login_redirect(r.url):
            sms_client.cancel(handle)
            return sentinel_data, _failure_result("phone_already_registered_or_login_redirect", email=phone)

        registered, register_payload, sentinel_data = _phone_user_register(
            session,
            base_headers,
            auth_base=auth_base,
            did=did,
            phone=phone,
            password=password,
            sentinel_data=sentinel_data,
            config=config,
            proxy=proxy,
        )
        if not registered:
            sms_client.cancel(handle)
            return sentinel_data, _failure_result(str(register_payload), email=phone)

        # Step 4: Wait for SMS code from SMSBower
        tick("4-Wait SMS code")
        _emit(_LOGGER, f"[*] Waiting for SMS code on {phone}...")
        code_result = sms_client.wait_for_code(handle, timeout=180, poll_interval=5)
        tock()
        # ``wait_for_code`` returns the code string itself (Optional[str]), not a
        # mapping; treating it as a dict raised AttributeError and killed the run.
        if not code_result:
            sms_client.cancel(handle)
            return sentinel_data, _failure_result("sms_code_timeout", email=phone)
        sms_code = code_result
        _emit(_LOGGER, f"[*] SMS code received: {sms_code}")

        validated, validate_payload, continue_url = _phone_validate_otp(
            session,
            base_headers,
            auth_base=auth_base,
            did=did,
            sms_code=sms_code,
            sentinel_token=sentinel_data["sentinel_token"],
        )
        if not validated:
            sms_client.cancel(handle)
            return sentinel_data, _failure_result(validate_payload, email=phone)
        # Mark SMSBower activation as complete
        try:
            sms_client.complete(handle)
        except Exception:
            pass

        created, create_payload, sentinel_data = _phone_create_account(
            session,
            base_headers,
            sentinel_data,
            auth_base=auth_base,
            did=did,
            full_name=full_name,
            birthdate=birthdate,
            continue_url=continue_url,
            config=config,
            proxy=proxy,
        )
        if not created:
            return sentinel_data, _failure_result(create_payload, email=phone)
    except Exception as e:
        safe_tock()
        try:
            sms_client.cancel(handle)
        except Exception:
            pass
        return sentinel_data, _failure_result(f"transport_error: {e}", email=phone)
    return sentinel_data, None


def run_phone_register(
    proxy=None,
    password=None,
    sentinel_data=None,
    codex_oauth=True,
    smsbower_country=None,
    smsbower_api_key=None,
    bind_email=None,
):
    """Register a ChatGPT account via phone number (SMS OTP), then optionally bind email."""
    del bind_email
    tl().clear()
    select_auth_fingerprint(rotate=True)

    config = current_config_data()
    auth_base = config["chatgpt"].get("auth_base_url", endpoints.AUTH_BASE)
    chat_base = config["chatgpt"].get("chat_base_url", endpoints.CHATGPT_BASE)

    # Load the selected provider's config before buying a number so the proxy
    # can be matched to the phone country and verified first.
    phone_value = config.get("phone_reuse")
    _raw_phone_reuse_cfg: object = phone_value
    phone_reuse_cfg: Mapping = _raw_phone_reuse_cfg if isinstance(_raw_phone_reuse_cfg, Mapping) else {}
    provider, provider_cfg, api_key, endpoint = _provider_selection(phone_reuse_cfg, smsbower_api_key)
    country = smsbower_country or provider_cfg.get("country", "38")

    proxy_result = _select_phone_register_proxy(proxy, country=country, provider=provider, provider_cfg=provider_cfg)
    if not proxy_result.get("ok"):
        detail = proxy_result.get("error") or "phone_proxy_unavailable"
        return _failure_result(f"phone_proxy_unavailable: {detail}")
    proxy = proxy_result.get("proxy") or ""

    _emit(_LOGGER, f"[*] ChatGPT Phone Registration Started (country={country})")
    if proxy:
        _emit(
            _LOGGER,
            f"[*] Phone registration proxy ready: region={proxy_result.get('region', '')} ip={proxy_result.get('ip', '')}",
        )

    # Step 0: Acquire phone number from the selected provider
    tick("0-Acquire phone number")
    from .reuse import rental_client, rental_handle_for
    from .smsbower import normalize_phone

    sms_client = rental_client(provider, api_key, endpoint)
    try:
        activation = sms_client.get_number(service="dr", country=country)
    except Exception as e:
        safe_tock()
        return _failure_result(f"{provider}_get_number_failed: {e}")
    phone = normalize_phone(activation.phone)
    handle = rental_handle_for(provider, activation)
    _emit(_LOGGER, f"[*] Phone: {phone}  rental={handle}")
    tock()

    # Step 1: Establish the device identity. Flow tokens are minted immediately
    # before the protocol operations that consume them.
    if sentinel_data:
        _emit(_LOGGER, "[*] Using provided sentinel tokens")
    else:
        sentinel_data = {"oai_did": str(uuid.uuid4()), "sentinel_source": "node_sdk_runner"}

    # Step 2: Generate credentials
    password = password or generate_password()
    first, last = random_name()
    full_name = f"{first} {last}"
    birthdate = random_birthdate()
    did = sentinel_device_id(sentinel_data) or str(uuid.uuid4())
    session_logging_id = str(uuid.uuid4()).replace("-", "")

    # 密码是敏感凭据，绝不打印明文到 stdout（日志会被采集/分享）。
    # 跟 run_email 的 passwordless 分支保持一致的脱敏标记。
    _phone_display = f"{phone[:3]}***{phone[-3:]}" if phone and len(phone) >= 6 else "(none)"
    _emit(_LOGGER, f"[*] Phone: {_phone_display}  Password: [generated]  Name: {full_name}  Birth: {birthdate}")

    # Init session
    session = curl_requests.Session()
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    import_sentinel_cookies(session, sentinel_data, did)
    base_headers = openai_auth_headers(did, accept="application/json", include_trace=True)

    sentinel_data, failure = _phone_register_protocol_flow(
        session,
        base_headers,
        sms_client,
        handle,
        sentinel_data,
        auth_base=auth_base,
        chat_base=chat_base,
        did=did,
        session_logging_id=session_logging_id,
        phone=phone,
        password=password,
        full_name=full_name,
        birthdate=birthdate,
        config=config,
        proxy=proxy,
    )
    if failure is not None:
        return failure

    # Step 7: Fetch auth session for access_token
    access_token, id_token = _phone_fetch_auth_tokens(session, base_headers, chat_base=chat_base)
    if not access_token:
        return _failure_result("auth_session_no_token", email=phone, password=password)
    _emit(_LOGGER, "[*] Access token obtained")

    # Step 8: (Optional) Codex OAuth
    refresh_token = _phone_codex_refresh_token(session, access_token, did, proxy, phone) if codex_oauth else ""
    print_timings()
    return {
        "success": True,
        "email": phone,
        "phone": phone,
        "password": password,
        "name": full_name,
        "birthdate": birthdate,
        "access_token": access_token,
        "id_token": id_token,
        "refresh_token": refresh_token,
        "activation_id": activation.activation_id,
        "source": "phone_register",
        "timing": timing_summary(),
    }
