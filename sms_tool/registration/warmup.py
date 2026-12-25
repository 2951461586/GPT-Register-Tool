"""Protocol-lane post-signup warm-up (``registration.chatgpt_bootstrap.enabled``).

A protocol registration used to end the moment ``/api/auth/session`` handed out
an access token: one ``wham/usage`` probe, then silence.  A real browser lands on
ChatGPT and fires a few dozen reads (consent, settings, plan check, model list,
conversations ...) before the user does anything.  The 2026-10-11 iCloud cohort
(8 accounts, no 2FA, no warm-up) was revoked within minutes and the one account
re-checked through email OTP answered ``deleted or deactivated``; the reference
project (``turb-gpt-free-register`` ``core/chatgpt_bootstrap.py``) does this
warm-up and then lingers.  Whether the silence is the cause is **not** known --
this is the single-variable switch that makes it measurable.

Contract (inherited from the browser-lane module of the same name): decoration,
never a gate.  Read-only ``GET`` requests only, each failure is counted and
swallowed, a run of consecutive failures stops the walk, and nothing here may
change ``success``/``error`` of the registration.  Requests ride the registration
``curl_cffi`` session, so they carry the same cookies, exit and TLS fingerprint
that created the account -- a different client here would defeat the purpose.
"""

from __future__ import annotations

import logging
import random
import re
import time
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from ..transport.auth_headers import auth_impersonate, chatgpt_headers
from ..observability.operator_output import emit as _emit
from .cancel import cancellable_sleep
from .flags import registration_flag

if TYPE_CHECKING:  # pragma: no cover - import cycle guard for type checkers only
    from .state import RegistrationWorkflow

_LOGGER = logging.getLogger(__name__)

#: Read-only walk, the GET subset of the reference project's authenticated
#: bootstrap (its ``sentinel/chat-requirements`` POSTs are deliberately left out:
#: they need a generated proof and risk a half-built challenge).
WARMUP_PATHS = (
    "/user_granular_consent",
    "/settings/is_adult",
    "/accounts/optimized/check",
    "/me",
    "/accounts/check/v4-2023-04-27?timezone_offset_min={tz}",
    "/settings/user",
    "/system_hints?mode=basic",
    "/system_hints?mode=plugins&suggestions=true",
    "/system_hints?mode=custom_agents",
    "/models?iim=false&is_gizmo=false&supports_model_picker_upgrade_presets=true",
    "/calpico/chatgpt/rooms/summary?limit=10&include_pinned=true&include_magic_link=false",
    "/pins",
    "/conversations?offset=0&limit=28&order=updated&is_archived=false&is_starred=false",
    "/aip/first-party/eligibility",
)

#: A browser reports ``-Date.getTimezoneOffset()``; only the exits we register
#: through are listed, anything else reports UTC rather than a guessed zone.
_TZ_OFFSET_MIN = {"IN": 330, "VN": 420, "JP": 540, "KR": 540, "GB": 0, "DE": 60}


def tz_offset_minutes(country: Any) -> int:
    """``-Date.getTimezoneOffset()`` for an exit country; unknown reports UTC."""
    return _TZ_OFFSET_MIN.get(str(country or "").upper(), 0)


_MAX_CONSECUTIVE_FAILURES = 3
_PACE_SECONDS = (0.4, 1.6)
_MAX_DWELL_SECONDS = 300.0


def warmup_enabled(config: Any) -> bool:
    """``registration.chatgpt_bootstrap.enabled`` and ``.authenticated`` (default **off**)."""
    registration = config.get("registration") if isinstance(config, Mapping) else None
    section = registration.get("chatgpt_bootstrap") if isinstance(registration, Mapping) else None
    if not isinstance(section, Mapping):
        return False
    return _leaf_flag(section, "enabled", False) and _leaf_flag(section, "authenticated", True)


def _leaf_flag(section: Mapping[str, Any], key: str, default: bool) -> bool:
    # ``registration_flag`` reads ``registration.<key>``; reuse its two-sided
    # string/bool parsing for a leaf one level deeper.
    return registration_flag({"registration": {key: section.get(key, default)}}, key, default)


def dwell_range(config: Any) -> tuple[float, float]:
    """``registration.post_registration_dwell_seconds_range`` as ``(lo, hi)`` seconds."""
    registration = config.get("registration") if isinstance(config, Mapping) else None
    raw = str((registration or {}).get("post_registration_dwell_seconds_range") or "0,0") if registration else "0,0"
    try:
        values = [float(item.strip()) for item in raw.replace(";", ",").split(",") if item.strip()]
        lo = values[0] if values else 0.0
        hi = values[1] if len(values) > 1 else lo
    except (TypeError, ValueError):
        lo = hi = 0.0
    lo, hi = max(0.0, lo), max(0.0, hi)
    return (hi, lo) if hi < lo else (lo, hi)


_UUID_RE = re.compile(r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$", re.I)


def _warm_personal_account_id(accounts: Mapping[str, Any]) -> str:
    unique: dict[str, Mapping[str, Any]] = {}
    has_structure = False
    for key, value in accounts.items():
        if not isinstance(value, Mapping):
            continue
        raw_acc = value.get("account")
        account = raw_acc if isinstance(raw_acc, Mapping) else value
        if str(account.get("structure") or "").strip():
            has_structure = True
        raw_key = str(key or "").strip()
        aid = str(
            account.get("account_id") or account.get("id") or (raw_key if _UUID_RE.match(raw_key) else "")
        ).strip()
        if aid and aid != "default":
            unique[aid] = account
    for aid, account in unique.items():
        if str(account.get("structure") or "").strip().lower() == "personal":
            return aid
    if has_structure:
        return ""
    return next(iter(unique), "")


def _record_prefetched_accounts_check(runtime: Any, response: Any) -> dict[str, Any] | None:
    """Attach a 200 ``accounts/check`` JSON body to ``runtime.at_probe`` if valid."""
    json_fn = getattr(response, "json", None)
    if not callable(json_fn):
        return None
    try:
        body = json_fn()
    except (ValueError, TypeError, RuntimeError):
        return None
    if not isinstance(body, dict) or not isinstance(
        body.get("accounts") or (body.get("data") or {}).get("accounts"), dict
    ):
        return None
    at_probe = getattr(runtime, "at_probe", None)
    if isinstance(at_probe, dict):
        entry: dict[str, Any] = {
            "status_code": 200,
            "body": body,
            "fetched_at": int(time.time()),
        }
        at_probe["accounts_check"] = entry
        return entry
    return None


def _prefetch_coupons_on_warm_session(
    session: Any,
    chat_base: str,
    headers: dict[str, str],
    prefetched: dict[str, Any],
) -> None:
    """Piggyback read-only Plus & Team trial coupon probes onto the warm HTTP/2 session."""
    body = prefetched.get("body")
    if not isinstance(body, Mapping):
        return
    accounts = body.get("accounts")
    if not isinstance(accounts, Mapping):
        data = body.get("data")
        accounts = data.get("accounts") if isinstance(data, Mapping) else None
    if not isinstance(accounts, Mapping):
        return
    item = accounts.get("default") if isinstance(accounts.get("default"), Mapping) else None
    if item is None:
        item = next((v for k, v in accounts.items() if k != "default" and isinstance(v, Mapping)), None)
    if not isinstance(item, Mapping):
        return
    raw_acc = item.get("account")
    account = raw_acc if isinstance(raw_acc, Mapping) else {}
    raw_ent = item.get("entitlement")
    entitlement = raw_ent if isinstance(raw_ent, Mapping) else {}
    plan_type = str(account.get("plan_type") or "").strip().lower()
    if not entitlement.get("has_active_subscription") and plan_type in {"", "free"}:
        promo = item.get("eligible_promo_campaigns")
        plus_campaign = promo.get("plus") if isinstance(promo, Mapping) else None
        campaign_id = (
            str(plus_campaign.get("id") or "").strip() if isinstance(plus_campaign, Mapping) else ""
        ) or "plus-1-month-free"
        plus_url = (
            f"{chat_base}/backend-api/promo_campaign/check_coupon"
            f"?coupon={quote(campaign_id, safe='')}&is_coupon_from_query_param=true"
        )
        try:
            plus_resp = session.get(
                plus_url,
                headers=headers,
                timeout=10,
                impersonate=auth_impersonate(),
                allow_redirects=False,
            )
            if int(getattr(plus_resp, "status_code", 0) or 0) == 200:
                plus_body = plus_resp.json()
                if isinstance(plus_body, dict):
                    prefetched["plus_coupon"] = {
                        "status_code": 200,
                        "campaign_id": campaign_id,
                        "body": plus_body,
                    }
        except (OSError, TimeoutError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
            pass

    personal_id = _warm_personal_account_id(accounts)
    if not personal_id:
        return
    team_url = (
        f"{chat_base}/backend-api/promo_campaign/check_coupon?coupon=team-1-month-free&is_coupon_from_query_param=true"
    )
    team_headers = {**headers, "Chatgpt-Account-Id": personal_id}
    try:
        team_resp = session.get(
            team_url,
            headers=team_headers,
            timeout=10,
            impersonate=auth_impersonate(),
            allow_redirects=False,
        )
        if int(getattr(team_resp, "status_code", 0) or 0) == 200:
            team_body = team_resp.json()
            if isinstance(team_body, dict):
                prefetched["team_coupon"] = {
                    "status_code": 200,
                    "campaign_id": "team-1-month-free",
                    "account_id": personal_id,
                    "body": team_body,
                }
    except (OSError, TimeoutError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        pass


def _prefetch_exit_trace_on_warm_session(
    runtime: Any,
    session: Any,
    chat_base: str,
    headers: dict[str, str],
) -> None:
    """Piggyback ``cdn-cgi/trace`` onto the warm ``chatgpt.com`` HTTP/2 stream for sticky-SID exit IP attribution."""
    if not str(getattr(runtime, "proxy", "") or "").strip():
        return
    at_probe = getattr(runtime, "at_probe", None)
    if not isinstance(at_probe, dict) or str(at_probe.get("exit_ip") or "").strip():
        return
    try:
        trace_resp = session.get(
            f"{chat_base}/cdn-cgi/trace",
            headers={**headers, "Accept": "text/plain,*/*"},
            timeout=5,
            impersonate=auth_impersonate(),
            allow_redirects=False,
        )
        if int(getattr(trace_resp, "status_code", 0) or 0) != 200:
            return
        text = str(getattr(trace_resp, "text", "") or "")
        ip = ""
        loc = ""
        for raw_line in text.splitlines():
            key, sep, value = raw_line.partition("=")
            if not sep:
                continue
            k = key.strip()
            v = value.strip()
            if k == "ip" and v:
                ip = v
            elif k == "loc" and len(v) == 2 and v.isalpha():
                loc = v.upper()
        if ip:
            at_probe["exit_ip"] = ip
            if loc:
                at_probe["exit_country"] = loc
    except (OSError, TimeoutError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return


def prefetch_accounts_check_on_warm_session(workflow: RegistrationWorkflow) -> None:
    """Piggyback ``accounts/check`` and coupon probes onto the warm registration HTTP/2 stream.

    Eliminates redundant cold-connection ``accounts/check`` and ``check_coupon``
    round-trips during post-save promotion probing. Only runs on real transport
    sessions (``curl_options`` or ``_sms_http_backend``) and never alters
    registration outcome on failure.
    """
    s = workflow.runtime
    if not (s.access_token and s.session is not None):
        return
    if not (hasattr(s.session, "curl_options") or hasattr(s.session, "_sms_http_backend")):
        return
    chat_base = str(s.chat_base or "").rstrip("/")
    if not chat_base:
        return
    at_probe = getattr(s, "at_probe", None)
    if isinstance(at_probe, dict) and isinstance(at_probe.get("accounts_check"), dict):
        return
    country = str(getattr(workflow, "fingerprint_country", "") or "").upper()
    tz = _TZ_OFFSET_MIN.get(country, 0)
    url = f"{chat_base}/backend-api/accounts/check/v4-2023-04-27?timezone_offset_min={tz}"
    headers = chatgpt_headers(s.device_id, accept="application/json")
    headers["Authorization"] = f"Bearer {s.access_token}"
    headers["Referer"] = f"{chat_base}/"
    try:
        response = s.session.get(
            url,
            headers=headers,
            timeout=15,
            impersonate=auth_impersonate(),
            allow_redirects=False,
        )
        if int(getattr(response, "status_code", 0) or 0) == 200:
            prefetched = _record_prefetched_accounts_check(s, response)
            if prefetched is not None:
                _prefetch_coupons_on_warm_session(s.session, chat_base, headers, prefetched)
            _prefetch_exit_trace_on_warm_session(s, s.session, chat_base, headers)
    except (OSError, TimeoutError, RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        return


def run_post_signup_warmup(
    workflow: RegistrationWorkflow,
    *,
    sleep_fn: Callable[[float], None] | None = None,
    uniform_fn: Callable[[float, float], float] = random.uniform,
) -> dict[str, Any]:
    """Walk :data:`WARMUP_PATHS` with the fresh access token, then dwell. Never raises."""
    s = workflow.runtime
    if not warmup_enabled(workflow.config):
        return {"skipped": True, "reason": "disabled"}
    if not (s.success and s.access_token and s.session is not None):
        return {"skipped": True, "reason": "no_session"}

    country = str(getattr(workflow, "fingerprint_country", "") or "").upper()
    tz = _TZ_OFFSET_MIN.get(country, 0)
    base = f"{str(s.chat_base).rstrip('/')}/backend-api"
    headers = chatgpt_headers(s.device_id, accept="application/json")
    headers["Authorization"] = f"Bearer {s.access_token}"
    headers["Referer"] = f"{str(s.chat_base).rstrip('/')}/"

    def _pace(seconds: float) -> bool:
        """Sleep one interval; return True when batch cancellation interrupted it."""
        if sleep_fn is not None:
            sleep_fn(seconds)
            return False
        return bool(cancellable_sleep(seconds, poll_interval=min(2.0, max(0.1, seconds))))

    statuses: list[int] = []
    failures_in_row = 0
    cancelled_walk = False
    dwell = 0.0
    try:
        for index, path in enumerate(WARMUP_PATHS):
            status = 0
            try:
                response = s.session.get(
                    base + path.format(tz=tz),
                    headers=headers,
                    timeout=20,
                    impersonate=auth_impersonate(),
                    allow_redirects=False,
                )
                status = int(getattr(response, "status_code", 0) or 0)
                if status == 200 and path.startswith("/accounts/check/"):
                    _record_prefetched_accounts_check(s, response)
            except Exception:  # broad-except: compat
                status = 0
            statuses.append(status)
            failures_in_row = 0 if 200 <= status < 400 else failures_in_row + 1
            if failures_in_row >= _MAX_CONSECUTIVE_FAILURES:
                break
            if index + 1 < len(WARMUP_PATHS) and _pace(uniform_fn(*_PACE_SECONDS)):
                cancelled_walk = True
                break
        if not cancelled_walk:
            lo, hi = dwell_range(workflow.config)
            dwell = min(_MAX_DWELL_SECONDS, uniform_fn(lo, hi) if hi > lo else lo)
            if dwell > 0:
                _pace(dwell)
    except Exception:  # broad-except: compat
        dwell = 0.0
    result = {
        "ok": bool(statuses) and all(200 <= code < 400 for code in statuses),
        "attempted": len(statuses),
        "ok_count": sum(1 for code in statuses if 200 <= code < 400),
        "statuses": statuses,
        "dwell_seconds": round(dwell, 1),
    }
    _emit(
        _LOGGER,
        "  Post-signup warm-up: ok=%d/%d dwell=%.1fs statuses=%s",
        result["ok_count"],
        result["attempted"],
        result["dwell_seconds"],
        ",".join(str(code) for code in statuses),
    )
    return result


__all__ = [
    "WARMUP_PATHS",
    "dwell_range",
    "prefetch_accounts_check_on_warm_session",
    "run_post_signup_warmup",
    "tz_offset_minutes",
    "warmup_enabled",
]
