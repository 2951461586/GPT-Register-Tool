"""Batch protocol password setting (补设) for accounts without a password.

Two server-side routes decide the flow:

* Path A (the server already has a password record): ``authorize/continue`` ->
  ``GET /log-in/password?auth_page=...`` -> ``POST /api/accounts/password/send-otp``
  with ``{}`` -> email OTP -> ``POST /api/accounts/email-otp/validate`` ->
  ``POST /api/accounts/password/reset``.
* Path B (a truly passwordless account): ``GET /oauth/authorize`` with
  ``post_login_add_password=true`` -> ``/email-verification`` ->
  ``GET /api/accounts/email-otp/send`` -> email OTP -> validate ->
  ``POST /api/accounts/password/add``.

The route is discovered from the Path A send-otp answer (200 = reset, 400 =
passwordless, restart on Path B). A saved TOTP secret completes an MFA
challenge after the email code. A successful run stores the new password in
``accounts.password`` and the account's session JSON.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import parse_qs, quote, urlencode, urlparse

from .account_identity import bind_account_identity, resolve_account_proxy

_LOGGER = logging.getLogger(__name__)

_WORKER_ERRORS = (OSError, ValueError, RuntimeError, KeyError, TypeError, AttributeError)
_ALNUM_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
_PASSWORD_CLASS_SUFFIX = "Aa2#"
_WEB_CLIENT_ID = "app_X8zY6vW2pQ9tR3dE7nK1jL5gH"
_WEB_SCOPE = "openid email profile offline_access model.request model.read organization.read organization.write"


@dataclass(frozen=True)
class PasswordSetRequest:
    workers: int = 4
    force: bool = False
    timeout: int = 180
    otp_timeout: int = 300
    proxy: str | None = None


def generate_strong_password(length: int = 14) -> str:
    """Random password with upper/lower/digit/symbol classes guaranteed."""
    size = max(8, int(length or 14))
    chars = [secrets.choice(_ALNUM_CHARS) for _ in range(size)]
    chars.extend(_PASSWORD_CLASS_SUFFIX)
    for index in range(len(chars) - 1, 0, -1):
        swap = secrets.randbelow(index + 1)
        chars[index], chars[swap] = chars[swap], chars[index]
    return "".join(chars)


def _safe_error(value: Any) -> str:
    text = re.sub(r"((?:https?|socks5h?)://)[^@\s/]+@", r"\1[REDACTED]@", str(value or ""), flags=re.IGNORECASE)
    return text[:300]


def _auth_page_of(url: Any) -> str:
    parsed = urlparse(str(url or ""))
    query = parse_qs(parsed.query)
    for key in ("auth_page", "authPage"):
        values = query.get(key) or []
        if values and str(values[0]).strip():
            return str(values[0]).strip()
    return ""


def _page_type(payload: Any) -> str:
    if not isinstance(payload, Mapping):
        return ""
    page = payload.get("page")
    if isinstance(page, Mapping):
        return str(page.get("type") or "").strip().lower()
    return str(payload.get("page_type") or "").strip().lower()


def _password_step_ready(payload: Any) -> bool:
    """The validate / MFA response reached the new-password step."""
    page_type = _page_type(payload)
    return page_type in {"reset_password_new_password", ""}


def _passwordless_registration(account: Mapping[str, Any]) -> bool:
    mode = str(account.get("registration_mode") or "").strip().lower().replace("-", "_")
    if mode in {"passwordless", "passwordless_signup", "login_or_signup", "har"}:
        return True
    return bool(account.get("password_unknown"))


def _account_data(record: Mapping[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    raw = str(record.get("raw_json") or "").strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            data.update(parsed)
    session_path = str(record.get("json_path") or data.get("json_path") or "").strip()
    if session_path and Path(session_path).is_file():
        try:
            parsed_session = json.loads(Path(session_path).read_text(encoding="utf-8-sig"))
        except (OSError, TypeError, ValueError):
            parsed_session = None
        if isinstance(parsed_session, dict):
            data.update(parsed_session)
    for key, value in record.items():
        if value not in (None, ""):
            data[key] = value
    email = str(record.get("email") or data.get("email") or "").strip().lower()
    if email:
        data["email"] = email
    mailbox_raw = data.get("mailbox")
    mailbox: dict[str, Any] = dict(mailbox_raw) if isinstance(mailbox_raw, Mapping) else {}
    for key, column in (
        ("email", "email"),
        ("provider", "mailbox_provider"),
        ("source", "mailbox_source"),
        ("token", "mailbox_token"),
        ("purchase_id", "purchase_id"),
        ("project_name", "project_name"),
        ("price", "price"),
        ("purchase_total_cost", "purchase_total_cost"),
        ("balance_after", "balance_after"),
    ):
        value = record.get(column)
        if value not in (None, "") and not mailbox.get(key):
            mailbox[key] = value
    if email and not mailbox.get("email"):
        mailbox["email"] = email
    if mailbox:
        data["mailbox"] = mailbox
    return data


def _store_api() -> SimpleNamespace:
    from ..observability import operator_output
    from ..storage import get_account_record, list_account_records, update_account_password

    return SimpleNamespace(
        get_account_record=get_account_record,
        list_account_records=list_account_records,
        update_account_password=update_account_password,
        emit=operator_output.emit,
    )


def _auth_api() -> SimpleNamespace:
    from ..auth_flow import (
        _auth_request_headers,
        _complete_existing_login_totp,
        _is_mfa_challenge_payload,
        _json_or_raw,
        _response_next_url,
        _validate_email_otp,
        auth_impersonate,
        current_config_data,
        openai_auth_headers,
        poll_email_otp,
        request_with_retry,
    )

    return SimpleNamespace(
        _auth_request_headers=_auth_request_headers,
        _complete_existing_login_totp=_complete_existing_login_totp,
        _is_mfa_challenge_payload=_is_mfa_challenge_payload,
        _json_or_raw=_json_or_raw,
        _response_next_url=_response_next_url,
        _validate_email_otp=_validate_email_otp,
        auth_impersonate=auth_impersonate,
        current_config_data=current_config_data,
        openai_auth_headers=openai_auth_headers,
        poll_email_otp=poll_email_otp,
        request_with_retry=request_with_retry,
    )


def _transport_api() -> SimpleNamespace:
    from ..transport import auth_headers, endpoints, http_backend, tls_fingerprint

    return SimpleNamespace(
        auth_headers=auth_headers,
        endpoints=endpoints,
        http_backend=http_backend,
        tls_fingerprint=tls_fingerprint,
    )


def _mailbox_for(account: Mapping[str, Any]) -> Any:
    from ..codex import oauth as codex_oauth

    mailbox = codex_oauth._mailbox_from_data(dict(account))
    if mailbox is not None:
        return mailbox
    email = str(account.get("email") or "").strip().lower()
    if not email:
        return None
    from ..mailbox import router as mailbox_router

    try:
        pool = mailbox_router.load_mailbox_pool()
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        return None
    for candidate in pool:
        if str(getattr(candidate, "email", "") or "").strip().lower() == email:
            return candidate
    return None


def _issue_sentinel(session: Any, did: str, proxy: str | None, flow: str) -> tuple[str, str]:
    from ..sentinel import issue_sentinel_flow

    issued = issue_sentinel_flow(flow=flow, device_id=did, session=session, proxy=proxy)
    return str(issued.token or ""), str(issued.so_token or "")


def load_password_set_accounts(emails: Iterable[str] | None = None) -> list[dict[str, Any]]:
    requested = {str(item or "").strip().lower() for item in (emails or []) if str(item or "").strip()}
    rows = _store_api().list_account_records()
    result: list[dict[str, Any]] = []
    for row in rows:
        if not row.get("email"):
            continue
        data = _account_data(row)
        email = str(data.get("email") or "").strip().lower()
        if not email:
            continue
        if not requested or email in requested:
            result.append(data)
    return result


def _bases(api: SimpleNamespace, transport_api: SimpleNamespace) -> tuple[str, str]:
    cfg = api.current_config_data()
    raw_chat = cfg.get("chatgpt") if isinstance(cfg, Mapping) else None
    chat_cfg = raw_chat if isinstance(raw_chat, Mapping) else {}
    endpoints = transport_api.endpoints
    auth_base = str(chat_cfg.get("auth_base_url") or endpoints.AUTH_BASE).rstrip("/")
    chat_base = str(chat_cfg.get("chat_base_url") or endpoints.CHATGPT_BASE).rstrip("/")
    return auth_base, chat_base


def _open_context(
    account: Mapping[str, Any],
    proxy: str | None,
    api: SimpleNamespace,
    transport_api: SimpleNamespace,
) -> SimpleNamespace:
    identity = bind_account_identity(account)
    try:
        transport_api.auth_headers.select_auth_fingerprint(rotate=True)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    did = str(identity.get("device_id") or account.get("device_id") or uuid.uuid4())
    logging_id = str(identity.get("auth_session_logging_id") or uuid.uuid4().hex)
    session = transport_api.http_backend.new_session(proxy=proxy or "")
    try:
        transport_api.tls_fingerprint.apply_to_session(session)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    try:
        session.cookies.set("oai-did", did, domain=".openai.com", path="/")
    except (AttributeError, TypeError, ValueError, RuntimeError):
        pass
    auth_base, chat_base = _bases(api, transport_api)
    base_headers = api.openai_auth_headers(
        did,
        accept="application/json",
        include_trace=True,
        session_id=logging_id,
    )
    return SimpleNamespace(
        session=session,
        did=did,
        logging_id=logging_id,
        base_headers=base_headers,
        auth_base=auth_base,
        chat_base=chat_base,
        proxy=proxy,
        referer="",
        transport=transport_api,
    )


def _close_context(ctx: SimpleNamespace) -> None:
    close = getattr(getattr(ctx, "session", None), "close", None)
    if callable(close):
        try:
            close()
        except (OSError, RuntimeError, AttributeError):
            pass


def _headers(
    ctx: SimpleNamespace,
    api: SimpleNamespace,
    referer: str,
    sentinel: tuple[str, str] = ("", ""),
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    token, so_token = sentinel
    return api._auth_request_headers(
        ctx.base_headers,
        did=ctx.did,
        referer=referer,
        origin=ctx.auth_base,
        sentinel_token=token,
        sentinel_so_token=so_token,
        extra=dict(extra or {}),
    )


def _poll_code(
    api: SimpleNamespace,
    mailbox: Any,
    request: PasswordSetRequest,
    proxy: str | None,
    issued_after: int,
) -> str:
    return str(
        api.poll_email_otp(
            mailbox,
            subject_keyword="",
            timeout=max(30, int(request.otp_timeout or 300)),
            issued_after_unix=issued_after,
            proxy=proxy,
        )
        or ""
    ).strip()


def _validate_otp(
    ctx: SimpleNamespace,
    api: SimpleNamespace,
    code: str,
) -> tuple[bool, Any, tuple[str, str]]:
    token, so_token = _issue_sentinel(ctx.session, ctx.did, ctx.proxy, "email_otp_validate")
    ok, data = api._validate_email_otp(
        ctx.session,
        ctx.auth_base,
        ctx.base_headers,
        code,
        sentinel_data={"sentinel_token": token, "sentinel_so_token": so_token},
        use_sentinel=True,
    )
    return bool(ok), data, (token, so_token)


def _complete_mfa(
    ctx: SimpleNamespace,
    api: SimpleNamespace,
    payload: Any,
    account: Mapping[str, Any],
    sentinel: tuple[str, str],
) -> dict[str, Any]:
    if not api._is_mfa_challenge_payload(payload):
        return {"ok": True, "data": payload}
    secret = str(account.get("totp_secret") or "").strip()
    if not secret:
        return {"ok": False, "stage": "mfa", "error": "totp_secret_missing"}
    result = api._complete_existing_login_totp(
        ctx.session,
        ctx.auth_base,
        ctx.base_headers,
        payload,
        did=ctx.did,
        sentinel_token=sentinel[0],
        sentinel_so_token=sentinel[1],
        totp_secret=secret,
    )
    if not isinstance(result, Mapping) or not result.get("ok"):
        error = str((result or {}).get("error") if isinstance(result, Mapping) else "") or "mfa_failed"
        return {"ok": False, "stage": "mfa", "error": error}
    data = result.get("data")
    return {"ok": True, "data": data if isinstance(data, dict) else payload}


def _submit_password(
    ctx: SimpleNamespace,
    api: SimpleNamespace,
    route: str,
    password: str,
) -> dict[str, Any]:
    path = "/api/accounts/password/reset" if route == "reset" else "/api/accounts/password/add"
    token, so_token = _issue_sentinel(ctx.session, ctx.did, ctx.proxy, "password_reset")
    referer = ctx.referer or f"{ctx.auth_base}/email-verification"
    headers = _headers(
        ctx,
        api,
        referer,
        (token, so_token),
        {"Content-Type": "application/json"},
    )
    response = api.request_with_retry(
        ctx.session,
        "post",
        f"{ctx.auth_base}{path}",
        label="Set account password",
        json={"password": password},
        headers=headers,
        impersonate=api.auth_impersonate(),
    )
    status = int(getattr(response, "status_code", 0) or 0)
    if status == 200:
        return {"ok": True}
    body = api._json_or_raw(response, limit=300)
    return {
        "ok": False,
        "stage": "password_set",
        "error": _safe_error(f"password_set_failed:{status}:{json.dumps(body, ensure_ascii=False, default=str)}"),
    }


def _finish_with_otp(
    ctx: SimpleNamespace,
    api: SimpleNamespace,
    account: Mapping[str, Any],
    mailbox: Any,
    request: PasswordSetRequest,
    proxy: str | None,
    route: str,
    password: str,
    sent_at: int,
) -> dict[str, Any]:
    code = _poll_code(api, mailbox, request, proxy, sent_at)
    if not code:
        return {"ok": False, "stage": "otp", "error": "otp_timeout"}
    ok, data, sentinel = _validate_otp(ctx, api, code)
    if not ok:
        return {
            "ok": False,
            "stage": "otp_validate",
            "error": _safe_error(f"email_otp_validate_failed:{json.dumps(data, ensure_ascii=False, default=str)}"),
        }
    mfa = _complete_mfa(ctx, api, data, account, sentinel)
    if not mfa.get("ok"):
        return mfa
    payload = mfa.get("data")
    if not _password_step_ready(payload):
        return {
            "ok": False,
            "stage": "password_step",
            "error": f"password_step_not_ready:{_page_type(payload) or 'unknown'}",
        }
    return _submit_password(ctx, api, route, password)


def _run_reset_path(
    ctx: SimpleNamespace,
    api: SimpleNamespace,
    account: Mapping[str, Any],
    mailbox: Any,
    request: PasswordSetRequest,
    proxy: str | None,
    password: str,
) -> dict[str, Any]:
    email = str(account.get("email") or "").strip().lower()
    token, so_token = _issue_sentinel(ctx.session, ctx.did, ctx.proxy, "authorize_continue")
    headers = _headers(
        ctx,
        api,
        f"{ctx.auth_base}/log-in",
        (token, so_token),
        {"Content-Type": "application/json"},
    )
    response = api.request_with_retry(
        ctx.session,
        "post",
        f"{ctx.auth_base}/api/accounts/authorize/continue",
        label="Password set authorize continue",
        json={"username": {"value": email, "kind": "email"}},
        headers=headers,
        impersonate=api.auth_impersonate(),
    )
    status = int(getattr(response, "status_code", 0) or 0)
    if status != 200:
        return {"ok": False, "stage": "authorize", "error": f"authorize_continue_failed:{status}"}
    body = api._json_or_raw(response, limit=1000)
    continue_url = api._response_next_url(response, ctx.auth_base)
    auth_page = _auth_page_of(continue_url)
    if not auth_page and isinstance(body, Mapping):
        auth_page = _auth_page_of(body.get("continue_url"))
    if not auth_page:
        return {"ok": False, "stage": "authorize", "error": "auth_page_missing"}
    page_url = f"{ctx.auth_base}/log-in/password?auth_page={quote(auth_page)}"
    page_headers = {
        **ctx.base_headers,
        "Accept": "text/html,application/xhtml+xml",
        "Referer": ctx.referer or f"{ctx.auth_base}/log-in",
        "Origin": ctx.auth_base,
    }
    page = api.request_with_retry(
        ctx.session,
        "get",
        page_url,
        label="Password page load",
        headers=page_headers,
        impersonate=api.auth_impersonate(),
    )
    page_status = int(getattr(page, "status_code", 0) or 0)
    if page_status not in (200, 204, 304):
        return {"ok": False, "stage": "password_page", "error": f"password_page_failed:{page_status}"}
    ctx.referer = page_url
    token, so_token = _issue_sentinel(ctx.session, ctx.did, ctx.proxy, "authorize_continue")
    send_headers = _headers(ctx, api, page_url, (token, so_token), {"Content-Type": "application/json"})
    sent_at = int(time.time())
    send = api.request_with_retry(
        ctx.session,
        "post",
        f"{ctx.auth_base}/api/accounts/password/send-otp",
        label="Password send otp",
        json={},
        headers=send_headers,
        impersonate=api.auth_impersonate(),
    )
    send_status = int(getattr(send, "status_code", 0) or 0)
    if send_status == 400:
        return {"ok": False, "route": "add", "error": "password_send_otp_400"}
    if send_status not in (200, 202, 204):
        return {"ok": False, "stage": "send_otp", "error": f"password_send_otp_failed:{send_status}"}
    return _finish_with_otp(
        ctx,
        api,
        account,
        mailbox,
        request,
        proxy,
        "reset",
        password,
        sent_at,
    )


def _add_password_authorize_url(ctx: SimpleNamespace, email: str, transport_api: SimpleNamespace) -> str:
    state = secrets.token_urlsafe(16)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")
    redirect_uri = f"{ctx.chat_base}/api/auth/callback/openai"
    audience = f"{transport_api.endpoints.API_BASE}/v1"
    params = {
        "client_id": _WEB_CLIENT_ID,
        "scope": _WEB_SCOPE,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "audience": audience,
        "device_id": ctx.did,
        "prompt": "login",
        "screen_hint": "login_or_signup",
        "reauth": "password",
        "max_age": "0",
        "login_hint": email,
        "post_login_add_password": "true",
        "ccaps": "login_methods chatgpt_login_finalizer_v1",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{ctx.auth_base}/oauth/authorize?{urlencode(params)}"


def _run_add_path(
    ctx: SimpleNamespace,
    api: SimpleNamespace,
    account: Mapping[str, Any],
    mailbox: Any,
    request: PasswordSetRequest,
    proxy: str | None,
    password: str,
) -> dict[str, Any]:
    email = str(account.get("email") or "").strip().lower()
    authorize_url = _add_password_authorize_url(ctx, email, ctx.transport)
    authorize_headers = {
        **ctx.base_headers,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Referer": f"{ctx.chat_base}/",
        "Origin": ctx.auth_base,
    }
    response = api.request_with_retry(
        ctx.session,
        "get",
        authorize_url,
        label="Add password authorize",
        headers=authorize_headers,
        allow_redirects=True,
        impersonate=api.auth_impersonate(),
    )
    status = int(getattr(response, "status_code", 0) or 0)
    current_url = str(getattr(response, "url", "") or "")
    auth_page = _auth_page_of(current_url)
    if auth_page:
        current_url = f"{ctx.auth_base}/email-verification?auth_page={quote(auth_page)}"
        page_headers = {
            **ctx.base_headers,
            "Accept": "text/html,application/xhtml+xml",
            "Referer": current_url,
            "Origin": ctx.auth_base,
        }
        page = api.request_with_retry(
            ctx.session,
            "get",
            current_url,
            label="Add password email verification page",
            headers=page_headers,
            impersonate=api.auth_impersonate(),
        )
        page_status = int(getattr(page, "status_code", 0) or 0)
        if page_status not in (200, 204, 304):
            return {
                "ok": False,
                "stage": "email_verification_page",
                "error": f"email_verification_page_failed:{page_status}",
            }
    elif status >= 400 or "email-verification" not in current_url.lower():
        return {"ok": False, "stage": "authorize", "error": f"add_password_authorize_failed:{status}"}
    ctx.referer = current_url or f"{ctx.auth_base}/email-verification"
    token, so_token = _issue_sentinel(ctx.session, ctx.did, ctx.proxy, "authorize_continue")
    send_headers = _headers(ctx, api, ctx.referer, (token, so_token))
    sent_at = int(time.time())
    send = api.request_with_retry(
        ctx.session,
        "get",
        f"{ctx.auth_base}/api/accounts/email-otp/send",
        label="Add password email otp send",
        headers=send_headers,
        impersonate=api.auth_impersonate(),
    )
    send_status = int(getattr(send, "status_code", 0) or 0)
    if send_status not in (200, 202, 204):
        return {"ok": False, "stage": "send_otp", "error": f"add_password_otp_send_failed:{send_status}"}
    return _finish_with_otp(
        ctx,
        api,
        account,
        mailbox,
        request,
        proxy,
        "add",
        password,
        sent_at,
    )


def set_account_password_one(
    account: Mapping[str, Any],
    request: PasswordSetRequest,
    *,
    password: str | None = None,
) -> dict[str, Any]:
    email = str(account.get("email") or "").strip().lower()
    if not email:
        return {"ok": False, "email": "", "error": "missing_email"}
    mailbox = _mailbox_for(account)
    if mailbox is None:
        return {"ok": False, "email": email, "stage": "mailbox", "error": "missing_mailbox"}
    api = _auth_api()
    transport_api = _transport_api()
    store = _store_api()
    cfg = api.current_config_data()
    proxy = resolve_account_proxy(
        account,
        fallback_proxy=request.proxy,
        config=cfg if isinstance(cfg, Mapping) else None,
    )
    new_password = str(password or "").strip() or generate_strong_password()
    ctx = _open_context(account, proxy, api, transport_api)
    try:
        result = _run_reset_path(ctx, api, account, mailbox, request, proxy, new_password)
        mode = "reset"
        if not result.get("ok") and result.get("route") == "add":
            _close_context(ctx)
            ctx = _open_context(account, proxy, api, transport_api)
            result = _run_add_path(ctx, api, account, mailbox, request, proxy, new_password)
            mode = "add"
        if not result.get("ok"):
            safe = {key: value for key, value in result.items() if key != "route"}
            safe.update({"email": email, "mode": mode})
            return safe
        saved = bool(store.update_account_password(email, new_password))
        if not saved:
            return {"ok": False, "email": email, "mode": mode, "stage": "storage", "error": "password_store_failed"}
        store.emit(_LOGGER, "[Password] %s -> %s", email, mode)
        return {"ok": True, "email": email, "mode": mode}
    finally:
        _close_context(ctx)


def set_password_batch(
    accounts: Iterable[Mapping[str, Any]],
    request: PasswordSetRequest,
    *,
    worker: Callable[[Mapping[str, Any], PasswordSetRequest], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    selected = [dict(item) for item in accounts if str(item.get("email") or "").strip()]
    if not selected:
        return {"ok": True, "total": 0, "success": 0, "failed": 0, "skipped": 0, "results": []}
    run_one = worker or set_account_password_one
    workers = max(1, min(int(request.workers or 1), 16, len(selected)))

    def run(index: int) -> tuple[int, dict[str, Any]]:
        account = selected[index]
        email = str(account.get("email") or "").strip().lower()
        has_local_password = bool(str(account.get("password") or "").strip())
        if not request.force and has_local_password and not _passwordless_registration(account):
            return index, {"ok": True, "skipped": True, "email": email, "mode": "skipped"}
        try:
            result = dict(run_one(account, request) or {})
        except _WORKER_ERRORS as exc:
            result = {"ok": False, "email": email, "error": _safe_error(exc)}
        result.setdefault("email", email)
        return index, result

    ordered: list[dict[str, Any] | None] = [None] * len(selected)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for future in as_completed([executor.submit(run, i) for i in range(len(selected))]):
            index, result = future.result()
            ordered[index] = result
    results = [item for item in ordered if item is not None]
    success = sum(1 for item in results if item.get("ok") and not item.get("skipped"))
    skipped = sum(1 for item in results if item.get("skipped"))
    failed = len(results) - success - skipped
    return {
        "ok": failed == 0,
        "total": len(results),
        "success": success,
        "failed": failed,
        "skipped": skipped,
        "results": results,
    }
