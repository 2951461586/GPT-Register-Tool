import json
import re
import time
from pathlib import Path

from curl_cffi import requests as curl_requests

from ..config import CFG
from ..kernel import cookie_header as cookie_header_owner
from ..kernel.paths import output_dir
from ..storage import get_account_record, list_paypal_accounts, upsert_account
from ..transport.http_client import _retry_after_seconds
from ..kernel.native_loader import load_native_module
from ..transport.http_utils import minimal_chatgpt_cookie_header
from ..transport import endpoints

_NATIVE_SESSION_REFRESH_PARSE = load_native_module(
    "sms-accounts-rs",
    "sms_accounts_rs.session_refresh_parse",
    "RUST_ANYTHING_UNIT_SESSION_REFRESH_PARSE",
)
_NATIVE_HAS_SESSION_COOKIE = getattr(_NATIVE_SESSION_REFRESH_PARSE, "_has_session_cookie", None)


def refresh_session(
    email="",
    session_file="",
    timeout=300,
    proxy=None,
    *,
    persist=True,
):
    """Refresh a ChatGPT session through the cookie-based protocol path.

    Browser-based re-login has been removed; recovery is protocol-only. Callers
    that need a full login when the cookie is dead should use the
    ``account_recovery`` chain (RT / cookie / protocol email-OTP / Codex OAuth).
    """
    data, json_path = load_seed_session(email=email, session_file=session_file)
    target_email = (email or data.get("email") or "").strip().lower()
    timeout = max(30, int(timeout or 300))
    return refresh_session_protocol(
        data,
        json_path,
        target_email,
        timeout,
        proxy=proxy,
        persist=persist,
    )


def _jwt_is_expired(token, *, skew_seconds: float = 60.0) -> bool:
    """True when ``token`` carries an ``exp`` at or before ``now + skew``.

    Dependency-free on purpose (``session_refresh`` is imported by the recovery
    chain before the account helpers exist) and conservative: a token without a
    readable ``exp`` is treated as *not* expired, because guessing the other way
    would fail accounts whose tokens the server still honours.
    """
    import base64
    import json as _json
    import time as _time

    try:
        part = str(token or "").split(".")[1]
        padded = part + "=" * (-len(part) % 4)
        claims = _json.loads(base64.urlsafe_b64decode(padded))
    except Exception:
        return False
    exp = claims.get("exp") if isinstance(claims, dict) else None
    # ``float(None)`` is a TypeError at runtime and a type error to the checker;
    # guard the type first so both agree (same shape as
    # ``agent_identity._token_expired``).
    if not isinstance(exp, (int, float, str)):
        return False
    try:
        return float(exp) <= _time.time() + float(skew_seconds)
    except (TypeError, ValueError):
        return False


def refresh_session_protocol(data, json_path, target_email, timeout, proxy=None, persist=True):
    cookie_header = minimal_chatgpt_cookie_header(data.get("cookie_header") or "")
    cookie_header = _ensure_session_cookie(cookie_header, data)
    if not _has_session_cookie(cookie_header):
        return {"ok": False, "email": target_email, "mode": "protocol", "error": "missing_session_cookie"}

    # Filled by ``_fetch_protocol_auth_session`` with the transport outcome, so
    # a failed refresh can say *which* hop failed instead of only "no token".
    detail = {}
    auth_session = _fetch_protocol_auth_session(cookie_header, timeout=timeout, proxy=proxy, detail=detail)
    access_token = session_token(auth_session, "accessToken", "access_token")
    oauth_refresh_token = session_token(auth_session, "refreshToken", "refresh_token")
    if not access_token:
        # ``detail`` separates the two cases that used to collapse into one
        # string.  A 200 without an accessToken means the session really is
        # dead; never getting past a non-2xx means this exit could not reach the
        # target at all (rate-limited / blocked).  Callers that retry on the
        # first but not the second need the distinction to be visible.
        failure = {
            "ok": False,
            "email": target_email,
            "mode": "protocol",
            "error": "auth_session_missing_access_token",
            "last_status": str(detail.get("last_status") or ""),
            "http_statuses": list(detail.get("http_statuses") or []),
        }
        retry_after = float(detail.get("retry_after") or 0.0)
        if retry_after:
            failure["retry_after"] = retry_after
        return failure

    # A dead session cookie still answers 200 -- with the token we already had.
    # Reporting ``ok: True`` for that made the recovery chain believe
    # ``web_session`` had worked while the next probe answered
    # ``401 invalid_jwt``; ``auto`` mode then skipped the escalation that could
    # actually have helped.  Measured 2026-11-05 on 38 iCloud accounts: the
    # "refreshed" token was byte-identical to the old one and 35 days past
    # ``exp``.
    if _jwt_is_expired(access_token):
        # Either shape means the same thing: this session cookie cannot mint a
        # live token.  It may echo the old token, or hand back a *different* one
        # that is already past ``exp`` (measured: 50 days past on the accounts
        # that were still failing).  Both must be failures -- an expired AT is
        # not a refresh, and reporting success made the chain skip the
        # escalation that could actually have helped.
        return {
            "ok": False,
            "email": target_email,
            "mode": "protocol",
            "error": "session_cookie_expired",
            "last_status": str(detail.get("last_status") or ""),
            "http_statuses": list(detail.get("http_statuses") or []),
        }

    refreshed = _merge_refreshed_session(
        data=data,
        target_email=target_email,
        auth_session=auth_session,
        access_token=access_token,
        oauth_refresh_token=oauth_refresh_token,
        cookie_header=cookie_header,
    )
    return _finish_session_refresh(refreshed, json_path, "protocol", persist)


def _finish_session_refresh(refreshed, json_path, mode, persist):
    if not persist:
        return {
            "ok": True,
            "mode": mode,
            "email": refreshed.get("email", ""),
            "refresh_token_status": refreshed["refresh_token_status"],
            "persisted": False,
            "data": refreshed,
        }
    json_path = save_refreshed(refreshed, json_path)
    return {
        "ok": True,
        "mode": mode,
        "email": refreshed.get("email", ""),
        "json_path": json_path,
        "refresh_token_status": refreshed["refresh_token_status"],
        "persisted": True,
    }


def _merge_refreshed_session(data, target_email, auth_session, access_token, oauth_refresh_token, cookie_header):
    refreshed = dict(data)
    if target_email:
        refreshed["email"] = target_email
    refreshed["success"] = True
    refreshed["access_token"] = access_token
    if isinstance(auth_session, dict) and "marketingEligibility" in auth_session:
        auth_session = {k: v for k, v in auth_session.items() if k != "marketingEligibility"}
    refreshed["auth_session"] = auth_session
    refreshed["cookie_header"] = cookie_header
    refreshed["oauth_refresh_token"] = oauth_refresh_token
    refreshed["refresh_token_status"] = "oauth_present" if oauth_refresh_token else "no_rt"
    refreshed["refresh_token_updated_at"] = int(time.time())
    refreshed["refreshed_at"] = int(time.time())
    return refreshed


def save_refreshed(refreshed, json_path):
    if not json_path:
        json_path = _new_session_path(refreshed)
    Path(json_path).parent.mkdir(parents=True, exist_ok=True)
    Path(json_path).write_text(json.dumps(refreshed, ensure_ascii=False, indent=2), encoding="utf-8")
    upsert_account(refreshed, json_path=json_path)
    return json_path


def _rehydrate_seed_from_record(data: dict, record: dict, *, has_session_file: bool) -> None:
    """Restore credential/mailbox columns stripped from safe_snapshot() back into seed data."""
    data.setdefault("email", record.get("email", ""))
    for key in (
        "mailbox_provider",
        "mailbox_source",
        "mailbox_token",
        "mailbox_refresh_token",
        "cookie_header",
        "totp_secret",
        "registration_country",
    ):
        if not str(data.get(key) or "").strip() and str(record.get(key) or "").strip():
            data[key] = record[key]
    if not has_session_file:
        for key in ("status", "registration_state"):
            if str(record.get(key) or "").strip():
                data[key] = record[key]


def load_seed_session(email="", session_file=""):
    if session_file:
        path = Path(session_file)
        data = _read_json(path)
        if not isinstance(data, dict):
            data = {}
        # Session snapshots intentionally omit mailbox credentials.  When a
        # caller supplies an explicit snapshot path, rehydrate the missing
        # mailbox columns from the canonical SQLite account record so recovery
        # can still use the configured mailbox provider.
        lookup_email = str(data.get("email") or email or "").strip().lower()
        if lookup_email:
            record = get_account_record(lookup_email)
            if record:
                _rehydrate_seed_from_record(data, record, has_session_file=True)
                if not str(data.get("password") or "").strip() and str(record.get("password") or "").strip():
                    data["password"] = record["password"]
        return data, str(path)
    if email:
        record = get_account_record(email)
        json_path = str(record.get("json_path") or "").strip()
        data = {}
        raw_json = str(record.get("raw_json") or "").strip()
        if raw_json:
            try:
                raw_data = json.loads(raw_json)
                if isinstance(raw_data, dict):
                    data.update(raw_data)
            except Exception:
                pass
        has_file = bool(json_path and Path(json_path).exists())
        if has_file:
            file_data = _read_json(Path(json_path))
            if isinstance(file_data, dict):
                data = {**data, **file_data}
        if record:
            _rehydrate_seed_from_record(data, record, has_session_file=has_file)
            data.setdefault("access_token", record.get("access_token", ""))
            data.setdefault("oauth_refresh_token", record.get("oauth_refresh_token", ""))
            db_password = str(record.get("password") or "").strip()
            if not db_password:
                data["password"] = ""
            return data, json_path
        for row in list_paypal_accounts(email=email):
            json_path = str(row.get("json_path") or "").strip()
            if json_path and Path(json_path).exists():
                return _read_json(Path(json_path)), json_path
    return ({"email": email.strip().lower()} if email else {}, "")


def _fetch_protocol_auth_session(cookie_header, timeout=300, proxy=None, detail=None, unreachable_after=3):
    """Return the auth-session body, or ``{}`` when the deadline expires.

    ``detail`` (optional, filled in place) receives ``last_status``,
    ``http_statuses`` and ``retry_after`` so the caller can tell a dead session
    (200 without an accessToken) from an exit that never reached the target.

    ``unreachable_after`` bounds how many *connection-level* failures (no HTTP
    response at all) this exit gets before the loop gives up.  A dead exit used
    to burn the strategy's whole budget -- measured 124s before the recovery
    chain moved to another exit -- while an HTTP-level failure such as a 403 is
    allowed to keep retrying, because those are observed to clear.  A 200 with no
    accessToken is a dead session, not an HTTP-level failure, and stops at once.
    """
    chat_base = CFG["chatgpt"].get("chat_base_url", endpoints.CHATGPT_BASE).rstrip("/")
    deadline = time.time() + max(5, int(timeout or 30))
    session = curl_requests.Session()
    if proxy:
        session.proxies = {"http": proxy, "https": proxy}
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/148.0.0.0 Safari/537.36",
        "Accept": "application/json",
        "Accept-Language": "en-US,en;q=0.9",
        "Origin": chat_base,
        "Referer": f"{chat_base}/",
        "Cookie": cookie_header,
    }
    last_status = ""
    statuses = []
    retry_after = 0.0
    connection_failures = 0
    while time.time() < deadline:
        try:
            response = session.get(
                f"{chat_base}/api/auth/session",
                headers=headers,
                impersonate="chrome124",
                timeout=30,
            )
            last_status = str(response.status_code)
            statuses.append(last_status)
            if response.status_code == 200:
                body = response.json()
                if _session_token(body, "accessToken", "access_token"):
                    print("[*] Protocol auth session refreshed.")
                    if detail is not None:
                        detail.update(
                            {
                                "last_status": last_status,
                                "http_statuses": statuses[-8:],
                                "retry_after": retry_after,
                            }
                        )
                    return body
                # A 200 with no accessToken is this function's own definition of a
                # dead session (see ``refresh_session_protocol``), so polling it for
                # the rest of the budget cannot change the answer. Measured
                # 2026-12-30: 46 of 232 ``web_session`` attempts ended
                # ``auth_session_missing_access_token`` after sleeping the whole 60 s
                # strategy budget, delaying the OTP that was the only strategy that
                # actually worked (187 of the 189 successful relogins that day).
                break
            elif response.status_code in {403, 429}:
                # The edge answers a blocked/rate-limited exit with Retry-After.
                # Retrying every 3s regardless is what turns a short block into a
                # long one, and the chain then reads the empty body as "dead
                # session" and falls through to the OTP strategy.
                retry_after = max(retry_after, _retry_after_seconds(response, default=0.0))
        except Exception as e:
            last_status = str(e)
            statuses.append(last_status)
            connection_failures += 1
            if connection_failures >= max(1, int(unreachable_after or 1)):
                break
        print(f"[*] Waiting for protocol auth session... {last_status}")
        remaining = max(0.0, deadline - time.time())
        wait = 3.0
        if retry_after and last_status in {"403", "429"}:
            if retry_after >= remaining:
                # The edge asked to wait longer than this strategy's entire
                # budget. Sleeping it out would spend the budget and still fail,
                # so stop here and let the caller try a different exit.
                break
            wait = max(wait, retry_after)
        time.sleep(min(wait, remaining))
    if detail is not None:
        detail.update(
            {
                "last_status": last_status,
                "http_statuses": statuses[-8:],
                "retry_after": retry_after,
            }
        )
    return {}


def _ensure_session_cookie(cookie_header, data):
    if _has_session_cookie(cookie_header):
        return cookie_header
    _raw_auth_session: object = data.get("auth_session")
    auth_session: dict = _raw_auth_session if isinstance(_raw_auth_session, dict) else {}
    session_token = (
        _session_token(auth_session, "sessionToken", "session_token") or str(data.get("session_token") or "").strip()
    )
    if not session_token:
        return cookie_header
    parts = [part.strip() for part in str(cookie_header or "").split(";") if part.strip()]
    parts.append(f"__Secure-next-auth.session-token={session_token}")
    return "; ".join(parts)


def _has_session_cookie(cookie_header):
    if _NATIVE_HAS_SESSION_COOKIE is not None and (cookie_header is None or isinstance(cookie_header, str)):
        return _NATIVE_HAS_SESSION_COOKIE(cookie_header)
    return cookie_header_owner.has_session_cookie(cookie_header)


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {}


def _request_auth_session(ctx):
    chat_base = CFG["chatgpt"].get("chat_base_url", endpoints.CHATGPT_BASE).rstrip("/")
    try:
        response = ctx.request.get(f"{chat_base}/api/auth/session", timeout=30000)
        if response.status == 200:
            body = response.json()
            return body if isinstance(body, dict) else {}
    except Exception:
        pass
    return {}


def _dict_section(source: object, key: str) -> dict:
    """``source[key]`` when it is a dict, else ``{}`` — no Optional leaking."""
    if isinstance(source, dict):
        value = source.get(key)
        if isinstance(value, dict):
            return value
    return {}


def auth_session_email(data):
    if not isinstance(data, dict):
        return ""
    session = _dict_section(data, "session")
    for source in (
        _dict_section(data, "user"),
        _dict_section(data, "account"),
        _dict_section(session, "user"),
        data,
    ):
        value = source.get("email")
        email = str(value or "").strip().lower()
        if email:
            return email
    return ""


def poll_auth_session(ctx, timeout):
    deadline = time.time() + timeout
    last_status = ""
    while time.time() < deadline:
        try:
            body = _request_auth_session(ctx)
            last_status = "200" if body else "unavailable"
            if session_token(body, "accessToken", "access_token"):
                print("[*] Auth session refreshed.")
                return body
        except Exception as e:
            last_status = str(e)
        print(f"[*] Waiting for auth session... {last_status}")
        time.sleep(3)
    raise RuntimeError("timed out waiting for ChatGPT auth session")


def session_token(data, *keys):
    if not isinstance(data, dict):
        return ""
    for key in keys:
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    session = data.get("session")
    if isinstance(session, dict):
        for key in keys:
            value = session.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


_auth_session_email = auth_session_email
_load_seed_session = load_seed_session
_poll_auth_session = poll_auth_session
_refresh_session_protocol = refresh_session_protocol
_save_refreshed = save_refreshed
_session_token = session_token


def _new_session_path(data):
    directory = output_dir(CFG)
    email = (data.get("email") or "unknown").replace("+", "")
    safe_email = re.sub(r"[^a-zA-Z0-9_.@-]+", "_", email)
    return str(directory / f"session_{safe_email}_{int(time.time())}.json")
