"""PayPal auto-payment orchestration: strategy selection and result persistence.

Extracted from ``sms_tool.paypal.auto``. Tries the reverse-engineered HTTP
protocol first, then nodriver, then an anti-detect browser (Camoucat with a
CloakBrowser fallback), and finally persists the outcome to the session file.
"""

from __future__ import annotations

import logging
import contextlib
import time
from typing import Any, Callable
from collections.abc import Mapping

from ..store.account_seed import extract_access_token as _extract_access_token
from ..store.account_seed import load_account_seed as _load_seed
from ..config import CFG
from .fingerprints import PAYPAL_USER_AGENT as _USER_AGENT
from ..utils import generate_password, random_name
from .config_picker import (
    _generate_alias_email,
    _pick_card_and_address,
    _save_paypal_result,
)
from .errors import _PayPalStepError
from .flow_steps import _run_browser_steps
from .session import _inject_navigator_overrides, _screenshot


_LOGGER = logging.getLogger(__name__)


def auto_pay(
    email: str = "",
    session_file: str = "",
    approval_url: str = "",
    proxy: str | None = None,
    headless: bool = False,
    timeout: int = 180,
    reverse_only: bool = False,
    link_factory: Callable[[str], dict[str, Any]] | None = None,
    reverse_pay: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Automatically complete PayPal payment for a ChatGPT account.

    Args:
        reverse_only: If True, only use reverse protocol (no browser fallback).
        reverse_pay: The reverse-protocol adapter, injected by the command
            adapter (Boundary Rule 21). This module must not import
            ``paypal_reverse``: a module-level import made the browser lane
            depend on the protocol lane, and a function-local one would only
            hide that edge from a dependency scan. Required whenever the
            reverse strategy is enabled -- ``_try_reverse_pay`` raises when it
            is missing rather than silently skipping the strategy.
    """
    cfg = CFG.get("paypal_auto") or {}
    if not cfg:
        return {"ok": False, "error": "paypal_auto not configured in config.json"}

    # 1. Load seed session
    data, json_path = _load_seed(email=email, session_file=session_file)
    target_email = (email or data.get("email") or "").strip().lower()
    if target_email:
        data["email"] = target_email

    access_token = _extract_access_token(data)
    if not access_token:
        return {"ok": False, "email": target_email, "error": "missing_access_token"}

    # 2. Consume the PayPal URL the caller owns. This layer must not
    # regenerate links (architecture.md Rule 6): generation creates a new
    # pending order, so repeating it here is an ambiguous external side
    # effect. The command adapter injects ``link_factory`` when lazy
    # generation is wanted; without one a missing URL is an explicit failure.
    paypal = data.get("paypal") or {}
    paypal_url = str(approval_url or paypal.get("url") or "").strip()
    if not paypal_url:
        if link_factory is None:
            return {
                "ok": False,
                "email": target_email,
                "error": "paypal_link_missing: pass approval_url or store a paypal.url first",
            }
        _LOGGER.info("%s", "[*] No PayPal URL found, generating via injected link factory...")
        paypal = link_factory(access_token)
        if not paypal.get("ok") or not paypal.get("url"):
            return {
                "ok": False,
                "email": target_email,
                "error": f"paypal_link_generation_failed: {paypal.get('error', '')}",
            }
        paypal_url = paypal["url"]
        data["paypal"] = paypal

    _LOGGER.info("%s", f"[*] PayPal URL: {paypal_url[:80]}...")

    # 3. Pick card + address + phone
    card, address = _pick_card_and_address(cfg)
    # No number source any more: the static phone pool that fed these two was
    # removed on 2026-09-22 (see sms_utils.NO_NUMBER_SOURCE_MESSAGE), and this
    # lane has no rental replacement yet. They stay empty rather than being
    # dropped from the signature, because every layer below still accepts a
    # source -- wiring one in is a change to this function alone. The SMS gates
    # report the absence explicitly instead of polling an empty URL.
    phone = ""
    sms_api_url = ""
    first_name, last_name = random_name()
    password = generate_password()
    alias_email = _generate_alias_email(target_email)

    _LOGGER.info(
        "%s", f"[*] Card: [REDACTED]  Name: {first_name} {last_name}  Email: {alias_email}  Phone: {phone or '(none)'}"
    )

    # 4. Try reverse protocol first
    use_reverse = cfg.get("reverse_engineering", True)
    result: dict[str, Any] = {"ok": False, "email": target_email}

    if use_reverse:
        result = _try_reverse_pay(
            paypal_url=paypal_url,
            card=card,
            address=address,
            first_name=first_name,
            last_name=last_name,
            alias_email=alias_email,
            password=password,
            phone=phone,
            sms_api_url=sms_api_url,
            cfg=cfg,
            proxy=proxy,
            cookie_header=data.get("cookie_header", ""),
            timeout=int(cfg.get("reverse_timeout", 60)),
            reverse_pay=reverse_pay,
        )

    # 5. Browser fallback (unless reverse_only or reverse succeeded)
    if not result.get("ok") and not reverse_only:
        if use_reverse:
            _LOGGER.info("%s", f"[*] Reverse protocol failed ({result.get('error', '')}), trying nodriver...")
        result = _browser_fallback_pay(
            paypal_url=paypal_url,
            card=card,
            address=address,
            profile={
                "first_name": first_name,
                "last_name": last_name,
                "alias_email": alias_email,
                "password": password,
                "phone": phone,
                "sms_api_url": sms_api_url,
            },
            cfg=cfg,
            proxy=proxy,
            headless=headless,
            cookie_header=data.get("cookie_header", ""),
        )

    # 6. Save results
    _persist_paypal_outcome(data, result, target_email=target_email, json_path=json_path)
    return result


def _browser_fallback_pay(
    *,
    paypal_url: str,
    card: Any,
    address: Any,
    profile: Mapping[str, str],
    cfg: Mapping[str, Any],
    proxy: str | None,
    headless: bool,
    cookie_header: str,
) -> dict[str, Any]:
    """5a nodriver first, then 5b Camoucat/CloakBrowser when nodriver fails."""
    common = {"paypal_url": paypal_url, "card": card, "address": address, **profile, "cfg": cfg, "proxy": proxy}
    result = _try_nodriver_pay(**common)
    if result.get("ok"):
        return result
    _LOGGER.info("%s", f"[*] nodriver failed ({result.get('error', '')}), falling back to browser")
    return _try_browser_pay(**common, headless=headless, cookie_header=cookie_header)


def _persist_paypal_outcome(data: dict[str, Any], result: dict[str, Any], *, target_email: str, json_path: str) -> None:
    """Step 6: record the outcome on the account payload / session file."""
    if result.get("ok"):
        saved_path = _record_paypal_success(data, result, target_email=target_email, json_path=json_path)
        _LOGGER.info("%s", f"[*] Payment completed. Session saved: {saved_path}")
        return
    data["paypal_status"] = result.get("error", "payment_failed").split(":")[0]
    data["success"] = False
    _save_paypal_result(data, json_path)
    _LOGGER.info("%s", f"[!] Payment failed: {result.get('error', '')}")


def _record_paypal_success(data: dict[str, Any], result: dict[str, Any], *, target_email: str, json_path: str) -> str:
    result.setdefault("email", target_email)
    result.setdefault("paypal_status", "completed")
    data["access_token"] = result.get("access_token", "")
    data["oauth_refresh_token"] = result.get("oauth_refresh_token", "")
    data["refresh_token_status"] = result.get("refresh_token_status", "")
    data["paypal_status"] = result.get("paypal_status", "")
    data["paypal_completed_at"] = int(time.time())
    data["success"] = True
    saved_path = _save_paypal_result(data, json_path)
    result["json_path"] = saved_path
    return saved_path


def _try_reverse_pay(
    paypal_url: str,
    card: dict,
    address: dict,
    first_name: str,
    last_name: str,
    alias_email: str,
    password: str,
    phone: str,
    sms_api_url: str,
    cfg: dict,
    proxy: str | None = None,
    cookie_header: str = "",
    timeout: int = 60,
    reverse_pay: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attempt PayPal payment via reverse-engineered HTTP protocol.

    ``reverse_pay`` is the protocol adapter, supplied by the caller (Boundary
    Rule 21). Omitting it is a wiring bug, so it raises instead of returning a
    failure dict: a failure dict would read as "the reverse protocol failed"
    and fall through to the browser engines, which is exactly the ambiguity this
    seam exists to remove.
    """
    if reverse_pay is None:
        raise RuntimeError(
            "reverse_pay_not_injected: _try_reverse_pay needs the paypal_reverse "
            "adapter; the command adapter injects try_reverse_pay (Boundary Rule 21)"
        )
    # The reverse protocol talks HTTP directly - there is no browser window, so
    # there is never a human in front of the page who could solve a CAPTCHA.
    # `_run_browser_pay` derives this from its `headless` argument; here the
    # value is fixed. (This used to reference an undefined `use_headless`, which
    # raised NameError on the first line and made the whole reverse path dead -
    # the caller's bare `except` swallowed it, so payments silently fell through
    # to nothing instead of reporting a failure.)
    use_headless = True
    sms_cfg = {
        "api_url": sms_api_url,
        "phone": phone,
        "poll_interval": int(cfg.get("sms_poll_interval", 5)),
        "timeout": int(cfg.get("sms_timeout", 120)),
        "manual_human_verification": bool(cfg.get("manual_human_verification", not use_headless)),
        "human_verification_timeout": int(cfg.get("human_verification_timeout", 300)),
    }

    _LOGGER.info("%s", "[*] Attempting reverse protocol...")
    result = reverse_pay(
        redirect_url=paypal_url,
        card=card,
        address=address,
        first_name=first_name,
        last_name=last_name,
        alias_email=alias_email,
        password=password,
        phone=phone,
        sms_cfg=sms_cfg,
        proxy=proxy,
        cookie_header=cookie_header,
        timeout=timeout,
    )

    if result.get("ok"):
        result.setdefault("paypal_status", "completed")
        result.setdefault("alias_email", alias_email)
        result.setdefault("card_last4", card["number"][-4:])
        result.setdefault("password", password)
        _LOGGER.info("%s", "[*] Reverse protocol succeeded!")
    else:
        _LOGGER.info("%s", f"[!] Reverse protocol failed: {result.get('error', '')}")

    return result


def _try_nodriver_pay(
    paypal_url: str,
    card: dict,
    address: dict,
    first_name: str,
    last_name: str,
    alias_email: str,
    password: str,
    phone: str,
    sms_api_url: str,
    cfg: dict,
    proxy: str | None = None,
) -> dict[str, Any]:
    """Attempt PayPal payment via nodriver (undetected Chrome)."""
    # Two dots, not one: `nodriver_paypal` lives in `sms_tool/`, not in this
    # `sms_tool/paypal/` subpackage. A single-dot import resolved to
    # `sms_tool.paypal.nodriver_paypal` and raised ModuleNotFoundError - but
    # only when this line ran, i.e. only once the reverse protocol had already
    # failed. That escaped `auto_pay`'s fallback chain and killed the Camoucat /
    # CloakBrowser attempt that comes after it.
    from ..browser.nodriver_paypal import run_nodriver_pay

    sms_cfg = {
        "api_url": sms_api_url,
        "phone": phone,
        "poll_interval": int(cfg.get("sms_poll_interval", 5)),
        "timeout": int(cfg.get("sms_timeout", 120)),
    }

    # Normalize proxy: bridge credential/http(s) upstreams to a local socks5h
    # endpoint the browser can consume; also restores remote-DNS semantics.
    # Two dots - `proxy_bridge` is in `sms_tool/`, see the note above.
    from ..proxy.bridge import proxy_for_browser

    nd_proxy, close_bridge = proxy_for_browser(proxy)

    _LOGGER.info("%s", "[*] Attempting nodriver payment flow...")
    try:
        result = run_nodriver_pay(
            paypal_url=paypal_url,
            card=card,
            address=address,
            first_name=first_name,
            last_name=last_name,
            alias_email=alias_email,
            password=password,
            phone=phone,
            sms_cfg=sms_cfg,
            proxy=nd_proxy or "",
            timeout=180,
        )
    finally:
        close_bridge()

    if result.get("ok"):
        result.setdefault("paypal_status", "completed")
        result.setdefault("alias_email", alias_email)
        result.setdefault("card_last4", card["number"][-4:])
        result.setdefault("password", password)
        _LOGGER.info("%s", "[*] nodriver payment succeeded!")
    else:
        _LOGGER.info("%s", f"[!] nodriver payment failed: {result.get('error', '')}")

    return result


def _try_browser_pay(
    paypal_url: str,
    card: dict,
    address: dict,
    first_name: str,
    last_name: str,
    alias_email: str,
    password: str,
    phone: str,
    sms_api_url: str,
    cfg: dict,
    proxy: str | None = None,
    headless: bool = False,
    cookie_header: str = "",
) -> dict[str, Any]:
    """Attempt PayPal payment via anti-detect browser automation.

    Prefers Camoucat (anti-detection Firefox with GeoIP matching);
    falls back to CloakBrowser if Camoucat is not installed.
    """
    sms_cfg = {
        "api_url": sms_api_url,
        "phone": phone,
        "poll_interval": int(cfg.get("sms_poll_interval", 5)),
        "timeout": int(cfg.get("sms_timeout", 120)),
    }
    debug_dir = cfg.get("debug_dir", "runtime/paypal_debug")
    debug_enabled = bool(cfg.get("debug_screenshots", True))
    use_headless = headless or bool(cfg.get("headless", False))
    sms_cfg["manual_human_verification"] = bool(cfg.get("manual_human_verification", not use_headless))
    sms_cfg["human_verification_timeout"] = int(cfg.get("human_verification_timeout", 300))

    # Normalize proxy: bridge credential/http(s) upstreams to a local socks5h
    # endpoint the browser can consume; also restores remote-DNS semantics.
    # Two dots - `proxy_bridge` is in `sms_tool/`, see the note above.
    from ..proxy.bridge import proxy_for_browser

    browser_proxy, close_bridge = proxy_for_browser(proxy)

    # Determine browser engine: prefer Camoucat, fall back to CloakBrowser
    browser_engine = cfg.get("browser_engine", "camoucat")
    # "camoufox" is the engine's pre-0.5.10 name; configs written before the
    # rename still carry it.
    use_camoucat = browser_engine in {"camoucat", "camoufox"}

    if use_camoucat:
        try:
            from camoucat.fingerprints import Screen  # pyright: ignore[reportMissingImports] -- camoucat's submodules are a runtime alias of camoucore.camoucat
            from camoucat.sync_api import Camoucat  # pyright: ignore[reportMissingImports] -- camoucat's submodules are a runtime alias of camoucore.camoucat

            del Camoucat, Screen
        except ImportError:
            _LOGGER.info("%s", "[*] Camoucat not installed, falling back to CloakBrowser")
            use_camoucat = False

    try:
        if not use_camoucat:
            return _try_browser_pay_cloakbrowser(
                paypal_url,
                card,
                address,
                first_name,
                last_name,
                alias_email,
                password,
                sms_cfg,
                debug_dir,
                debug_enabled,
                use_headless,
                browser_proxy,
                cookie_header,
                cfg,
            )

        return _try_browser_pay_camoucat(
            paypal_url,
            card,
            address,
            first_name,
            last_name,
            alias_email,
            password,
            sms_cfg,
            debug_dir,
            debug_enabled,
            use_headless,
            browser_proxy,
            cookie_header,
            cfg,
        )
    finally:
        close_bridge()


def _try_browser_pay_camoucat(
    paypal_url: str,
    card: dict,
    address: dict,
    first_name: str,
    last_name: str,
    alias_email: str,
    password: str,
    sms_cfg: dict,
    debug_dir: str,
    debug_enabled: bool,
    use_headless: bool,
    browser_proxy: str | None,
    cookie_header: str,
    cfg: dict,
) -> dict[str, Any]:
    """Attempt PayPal payment via Camoucat anti-detect browser."""
    import tempfile

    from camoucat.fingerprints import Screen  # pyright: ignore[reportMissingImports] -- camoucat's submodules are a runtime alias of camoucore.camoucat
    from camoucat.sync_api import Camoucat  # pyright: ignore[reportMissingImports] -- camoucat's submodules are a runtime alias of camoucore.camoucat

    _LOGGER.info("%s", "[*] Starting Camoucat anti-detect browser automation...")
    result: dict[str, Any] = {"ok": False, "email": alias_email}

    # Build proxy config for Camoucat
    cf_proxy = None
    if browser_proxy:
        from urllib.parse import urlparse as _urlparse

        pp = _urlparse(browser_proxy)
        cf_proxy = {
            "server": f"{pp.scheme}://{pp.hostname}:{pp.port}",
            "username": pp.username or "",
            "password": pp.password or "",
        }

    # Create temp profile for persistent context
    tmp_profile = tempfile.mkdtemp(prefix="paypal_camoucat_")

    # Camoucat options with anti-detection features
    camoucat_options = {
        "headless": True if use_headless else False,
        "humanize": True,
        "persistent_context": True,
        "user_data_dir": tmp_profile,
        "screen": Screen(max_width=1280, max_height=900),
        "proxy": cf_proxy,
        "geoip": bool(cfg.get("geoip", True)),
        "locale": "en-US",
        "extra_http_headers": {"Accept-Language": "en-US,en;q=0.9"},
    }

    step = "init"

    try:
        with Camoucat(**camoucat_options) as ctx:
            # Inject Navigator property overrides for fingerprint consistency
            _inject_navigator_overrides(ctx)

            _pages = getattr(ctx, "pages", None)
            page = _pages[0] if _pages else ctx.new_page()
            result = _run_browser_steps(
                page,
                ctx,
                paypal_url,
                card,
                address,
                first_name,
                last_name,
                alias_email,
                password,
                sms_cfg,
                debug_dir,
                debug_enabled,
                cookie_header,
                step,
            )
    except _PayPalStepError as e:
        result = {"ok": False, "error": f"step_{e.step}: {e.detail}", "failed_step": e.step}
    except Exception as e:
        result = {"ok": False, "error": f"step_{step}: {e}", "failed_step": step}
    finally:
        # Cleanup temp profile
        with contextlib.suppress(Exception):
            import shutil

            shutil.rmtree(tmp_profile, ignore_errors=True)

    return result


def _try_browser_pay_cloakbrowser(
    paypal_url: str,
    card: dict,
    address: dict,
    first_name: str,
    last_name: str,
    alias_email: str,
    password: str,
    sms_cfg: dict,
    debug_dir: str,
    debug_enabled: bool,
    use_headless: bool,
    browser_proxy: str | None,
    cookie_header: str,
    cfg: dict,
) -> dict[str, Any]:
    """Attempt PayPal payment via CloakBrowser (fallback)."""
    try:
        from cloakbrowser import launch
    except ImportError:
        return {"ok": False, "error": "browser_not_installed: pip install camoucat[geoip] or cloakbrowser"}

    _LOGGER.info("%s", "[*] Starting CloakBrowser automation (fallback)...")
    result: dict[str, Any] = {"ok": False, "email": alias_email}

    browser = launch(
        headless=use_headless,
        proxy=browser_proxy,
        humanize=True,
        timezone="America/New_York",
        locale="en-US",
    )
    ctx = browser.new_context(
        user_agent=_USER_AGENT,
        viewport={"width": 1280, "height": 900},
    )

    page = ctx.new_page()
    step = "init"

    try:
        result = _run_browser_steps(
            page,
            ctx,
            paypal_url,
            card,
            address,
            first_name,
            last_name,
            alias_email,
            password,
            sms_cfg,
            debug_dir,
            debug_enabled,
            cookie_header,
            step,
        )
    except _PayPalStepError as e:
        _screenshot(page, debug_dir, f"error_{e.step}", debug_enabled)
        result = {
            "ok": False,
            "error": f"step_{e.step}: {e.detail}",
            "failed_step": e.step,
        }
    except Exception as e:
        _screenshot(page, debug_dir, f"error_{step}", debug_enabled)
        result = {
            "ok": False,
            "error": f"step_{step}: {e}",
            "failed_step": step,
        }
    finally:
        browser.close()

    return result
