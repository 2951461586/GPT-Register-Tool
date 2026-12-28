"""Managed browser sessions for optional local and cloud registration drivers."""

from __future__ import annotations

import contextlib
import json
import logging
import os
import random
import shutil
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import unquote, urljoin, urlsplit

from curl_cffi import requests as curl_requests

from ...kernel.driver_env import driver_config as _driver_config
from ...proxy.bridge import open_browser_proxy_bridge
from ...proxy.entry import normalize_proxy_url
from ..base import BrowserRegistrationError
from ..browser_flow.decisions import DEFAULT_VIEWPORT_HEIGHT, DEFAULT_VIEWPORT_WIDTH
from ..browser_session import PlaywrightBrowserSession
from ..data_saver import BrowserDataSaverConfig
from ..stealth import apply_playwright_stealth
from .profiles import runtime_dir
from ..platform_patches import camoucat_launch_env

logger = logging.getLogger(__name__)


# `_driver_config` now lives in sms_tool/driver_env.py. `sms_tool.config` needed
# this same env-overlay logic for preflight and used to import it from here,
# which made config - imported by 64 modules - depend on the browser-driver
# package: a cycle. It now sits below both consumers. After the package split,
# the session classes in this module call this module-level binding, so patch
# `external_sessions.managed._driver_config`; the re-export on the
# `external_sessions` package is only a convenience for direct callers and
# patching it is a no-op.


def _require(value: Any, code: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise BrowserRegistrationError(code)
    return text


def _first(payload: Any, *paths: tuple[str, ...]) -> str:
    for path in paths:
        current = payload
        for key in path:
            if not isinstance(current, Mapping):
                current = None
                break
            current = current.get(key)
        if current is not None and str(current).strip():
            return str(current).strip()
    return ""


def _normalize_debugger_address(value: Any) -> str:
    """Turn Roxy's port-only debugger forms into a CDP HTTP URL."""
    text = str(value or "").strip()
    if not text:
        return ""
    if text.startswith(("ws://", "wss://", "http://", "https://")):
        return text
    if text.startswith(":") and text[1:].isdigit():
        return f"http://127.0.0.1{text}"
    if text.isdigit():
        return f"http://127.0.0.1:{text}"
    return f"http://{text}"


def _roxy_retryable(exc: Exception) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(
        marker in text
        for marker in (
            "timeout",
            "timed out",
            "connection",
            "temporarily",
            "unavailable",
            "reset",
            "refused",
            "http_408",
            "http_409",
            "http_425",
            "http_429",
            "http_500",
            "http_502",
            "http_503",
            "http_504",
        )
    )


class ConnectedPlaywrightSession(PlaywrightBrowserSession):
    """Base for services exposing an existing browser through CDP."""

    # Remote CDP contexts live on a separate browser process/container; Playwright's
    # local Node.js APIRequestContext (context.request) does NOT route through the
    # remote browser's proxy tunnel or BoringSSL TLS stack.
    _request_context_uses_session_egress: bool = False

    def _start_playwright(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise BrowserRegistrationError("browser_dependency_missing", "playwright") from exc
        self._playwright = sync_playwright().start()

    def _adopt_browser(self, browser: Any) -> None:
        self._request_context_uses_session_egress = False
        self.browser = browser
        contexts = list(getattr(browser, "contexts", []) or [])
        self.context = (
            contexts[0]
            if contexts
            else browser.new_context(
                locale=self.locale,
                timezone_id=self.timezone_id,
                viewport={"width": DEFAULT_VIEWPORT_WIDTH, "height": DEFAULT_VIEWPORT_HEIGHT},
            )
        )
        self.context.set_default_timeout(self.timeout_ms)
        pages = list(getattr(self.context, "pages", []) or [])
        self.page = pages[0] if pages else self.context.new_page()
        self.stealth_status = apply_playwright_stealth(
            self.context,
            self.page,
            label="connected-browser",
            provider_prefix=self.__class__.__name__.replace("BrowserSession", "").lower(),
        )
        self._attach_data_saver()

    def _close_connection(self, *, keep_browser_open: bool = False) -> None:
        if not keep_browser_open:
            for item in (self.context, self.browser):
                if item is None:
                    continue
                try:
                    item.close()
                except Exception as exc:
                    logger.debug("managed browser session cleanup ignored: %s", exc)
        if self._playwright is not None:
            try:
                self._playwright.stop()
            except Exception as exc:
                logger.debug("managed browser session cleanup ignored: %s", exc)
        self.page = None
        self.context = None
        self.browser = None
        self._playwright = None


class CloakBrowserSession(ConnectedPlaywrightSession):
    def __init__(self, *, config: Mapping[str, Any], **kwargs: Any) -> None:
        super().__init__(data_saver_config=config, **kwargs)
        self.driver_config = _driver_config(config, "cloak")
        self._persistent = False
        self._proxy_closer: Callable[[], None] | None = None

    def __enter__(self):
        try:
            from cloakbrowser import launch, launch_persistent_context
        except ImportError as exc:
            raise BrowserRegistrationError("browser_dependency_missing", "cloakbrowser") from exc
        raw_proxy = normalize_proxy_url(self.proxy) if bool(self.driver_config.get("use_proxy", True)) else ""
        hop_proxy = str(self.driver_config.get("hop_proxy") or "").strip() or None
        proxy = raw_proxy
        if raw_proxy and (hop_proxy or os.environ.get("GPT_PROXY_CHAIN_HOP") or os.environ.get("PROXY_CHAIN_HOP")):
            proxy, self._proxy_closer, _bridge = open_browser_proxy_bridge(raw_proxy, hop_proxy=hop_proxy)
        geoip = bool(self.driver_config.get("geoip", True))
        options: dict[str, Any] = {
            "headless": self.headless,
            "humanize": bool(self.driver_config.get("humanize", True)),
            "geoip": geoip,
        }
        if proxy:
            options["proxy"] = proxy
        configured_locale = str(self.driver_config.get("locale") or "").strip()
        configured_timezone = str(self.driver_config.get("timezone") or "").strip()
        # With GeoIP enabled, leaving these unset lets Cloak align language,
        # timezone and WebRTC with the browser's actual exit. Applying the
        # global en-US/New_York defaults here would override that provider
        # behavior and create an avoidable country/environment mismatch.
        locale = configured_locale or ("" if geoip else self.locale)
        timezone = configured_timezone or ("" if geoip else self.timezone_id)
        if locale:
            options["locale"] = locale
        if timezone:
            options["timezone"] = timezone
        seed = str(self.driver_config.get("fingerprint_seed") or "").strip()
        if seed:
            options["args"] = [f"--fingerprint={seed}"]
        license_key = str(self.driver_config.get("license_key") or "").strip()
        if license_key:
            options["license_key"] = license_key
        user_data_dir = str(self.driver_config.get("user_data_dir") or "").strip()
        try:
            if user_data_dir:
                self.context = launch_persistent_context(user_data_dir, **options)
                self._persistent = True
                self.browser = getattr(self.context, "browser", None) or self.context
                pages = list(getattr(self.context, "pages", []) or [])
                self.page = pages[0] if pages else self.context.new_page()
            else:
                self.browser = launch(**options)
                context_options: dict[str, Any] = {}
                if locale:
                    context_options["locale"] = locale
                if timezone:
                    context_options["timezone_id"] = timezone
                self.context = self.browser.new_context(**context_options)
                self.page = self.context.new_page()
            self.context.set_default_timeout(self.timeout_ms)
            self.stealth_status = apply_playwright_stealth(
                self.context,
                self.page,
                label="cloak",
                provider_prefix="cloak",
            )
            self._attach_data_saver()
            return self
        except BrowserRegistrationError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise BrowserRegistrationError("cloak_launch_failed", type(exc).__name__) from exc

    def close(self) -> None:
        keep_open = bool(self.driver_config.get("keep_browser_open", False))
        if keep_open:
            # keep_browser_open is an explicit operator/debug switch: the
            # locally launched browser and its playwright driver subprocess
            # stay alive and must be reaped by the operator. Say so instead of
            # leaking silently.
            logger.warning(
                "cloak keep_browser_open=True: browser left running for "
                "operator inspection; close it manually to free the process "
                "and driver handle"
            )
            self.page = None
            self.context = None
            self.browser = None
            self._playwright = None
            return
        super().close()


# Firefox (Camoucat) cannot spawn renderer/content processes on some Windows
# hosts while the content sandbox is enabled.  The failure mode is subtle: the
# browser process starts fine and Juggler reports "listening to the pipe", but
# every ``new_context().new_page()`` call then hangs forever (Playwright's
# ``launch_persistent_context`` times out for the same reason, because it also
# creates a page).  A GPU/compositor annotation ("RenderCompositorSWGL failed
# mapping default framebuffer, no dt") is the only hint in the browser log.
#
# The existing opt-out is passed only in the child's launch environment by
# platform_patches.camoucat_launch_env; the parent environment is untouched.


class CamoucatBrowserSession(ConnectedPlaywrightSession):
    """Browser session backed by the Camoucat anti-detect engine.

    Camoucat provides a hardened Firefox with built-in fingerprint injection,
    GeoIP-aware locale/timezone, and humanized input.  This wrapper follows
    the same contract as ``CloakBrowserSession``: a thin ``__enter__`` that
    launches the browser, sets ``self.browser``/``self.context``/``self.page``,
    and applies stealth overlays so the shared registration flow works
    unchanged.
    """

    # Camoucat cannot do lightweight per-account context reuse the way the stock
    # Playwright driver can.  Its sync API owns one event loop per ``Camoucat``
    # object (see camoucat.sync_api.Camoucat.__exit__'s #82 note): tearing the
    # loop down requires ``Camoucat.__exit__`` -> ``PlaywrightContextManager.
    # __exit__``.  The ``release_account_context`` / ``renew_account_context``
    # methods inherited from ``PlaywrightBrowserSession`` only close
    # ``self.context`` and leave that loop running, which leaks a "running"
    # asyncio loop into the caller thread.  The next retry's
    # ``Camoucat(**options).__enter__()`` then dies with
    # "It looks like you are using Playwright Sync API inside the asyncio loop"
    # because the caller thread still has a live loop.
    #
    # Declaring these as unsupported (None) makes the browser process pool fall
    # back to a full ``close()`` + relaunch on every account, which is the only
    # safe reuse model for Camoucat and stops the loop from leaking between
    # retry attempts.
    release_account_context = None  # type: ignore[assignment]
    renew_account_context = None  # type: ignore[assignment]

    def __init__(self, *, config: Mapping[str, Any], **kwargs: Any) -> None:
        super().__init__(data_saver_config=config, **kwargs)
        self.driver_config = _driver_config(config, "camoucat")
        self._persistent = False
        self._camoucat_ctx = None
        self._proxy_bridge_closer = None
        self._owned_profile: str | None = None
        self._launch_succeeded = False

    def __enter__(self):
        try:
            # Camoucat 0.5+ ships its own Screen dataclass with `.as_conditions()`
            # for fpgen; browserforge's Screen lacks it and fails on launch.
            from camoucat.fingerprints import Screen  # pyright: ignore[reportMissingImports] -- camoucat's submodules are a runtime alias of camoucore.camoucat
            from camoucat.sync_api import Camoucat  # pyright: ignore[reportMissingImports] -- camoucat's submodules are a runtime alias of camoucore.camoucat
        except ImportError as exc:
            raise BrowserRegistrationError("browser_dependency_missing", "camoucat") from exc
        raw_proxy = self.proxy if bool(self.driver_config.get("use_proxy", True)) else ""
        # Bridge the proxy for browser consumption.  Camoucat (Firefox) cannot
        # consume authenticated HTTP proxies directly; proxy_for_browser creates
        # a local SOCKS5 endpoint that the browser can use.  This matches the
        # pattern in paypal_auto._try_browser_pay_camoucat.
        browser_proxy = ""
        closer = None
        proxy_bridge = None
        using_bridge = False
        if raw_proxy:
            from ...proxy.bridge import needs_bridge, open_browser_proxy_bridge, proxy_for_browser

            if self.data_saver_config.enabled:
                force_bridge = bool(self.data_saver_config.blocked_proxy_hosts)
                browser_proxy, closer, proxy_bridge = open_browser_proxy_bridge(
                    raw_proxy,
                    blocked_hosts=self.data_saver_config.blocked_proxy_hosts,
                    connect_retries=self.data_saver_config.proxy_connect_retries,
                    force_bridge=force_bridge,
                )
                using_bridge = proxy_bridge is not None
            else:
                using_bridge = needs_bridge(raw_proxy)
                browser_proxy, closer = proxy_for_browser(raw_proxy)
        self._proxy_bridge_closer = closer
        # Camoucat's GeoIP detection cannot work through a local SOCKS5 bridge
        # (it fails with "InvalidIP: Failed to get IP address").  When bridging,
        # disable GeoIP and fall back to the configured locale/timezone.
        configured_geoip = bool(self.driver_config.get("geoip", True))
        geoip = configured_geoip and not using_bridge
        max_width = int(self.driver_config.get("max_width") or 1280)
        max_height = int(self.driver_config.get("max_height") or 900)
        options: dict[str, Any] = {
            "headless": self.headless,
            "humanize": bool(self.driver_config.get("humanize", True)),
            "geoip": geoip,
            "screen": Screen(max_width=max_width, max_height=max_height),
        }
        if browser_proxy:
            from urllib.parse import urlsplit as _urlsplit

            pp = _urlsplit(browser_proxy)
            # Convert socks5h:// to socks5:// — Firefox's proxy parser does
            # not recognize the "h" suffix; remote DNS is handled by the
            # bridge itself, so socks5:// is correct here.
            scheme = "socks5" if pp.scheme == "socks5h" else pp.scheme
            proxy_dict: dict[str, Any] = {
                "server": f"{scheme}://{pp.hostname}:{pp.port}",
                "username": pp.username or "",
                "password": pp.password or "",
            }
            options["proxy"] = proxy_dict
        configured_locale = str(self.driver_config.get("locale") or "").strip()
        configured_timezone = str(self.driver_config.get("timezone") or "").strip()
        # With GeoIP enabled (direct proxy, no bridge), leaving these unset lets
        # Camoucat align language, timezone and WebRTC with the proxy exit.
        # When GeoIP is disabled (bridged proxy), fall back to configured or
        # global defaults so the browser has a consistent environment.
        locale = configured_locale or ("" if geoip else self.locale)
        timezone = configured_timezone or ("" if geoip else self.timezone_id)
        if using_bridge:
            locale, timezone = self._bridged_geo_locale_timezone(
                str(raw_proxy or ""), configured_locale, configured_timezone, locale, timezone
            )
        if locale:
            options["locale"] = locale
        if timezone:
            # Camoucat passes unrecognised launch options through to Playwright's
            # ``launch_persistent_context``, which accepts ``timezone_id`` -- so
            # this belongs in the launch options.  It used to be assigned onto
            # the context afterwards, which was a no-op: Playwright's
            # BrowserContext has no ``timezone_id`` attribute, so the write only
            # created an instance field that nothing ever read (and raised
            # nothing, so the ``except: pass`` around it never fired either).
            options["timezone_id"] = timezone
        # Registration never needs WebRTC, and an unspoofed ICE candidate hands
        # any page our real egress IP -- the geo check only inspects the HTTP
        # exit, so this leak would otherwise pass every audit.  Camoucat turns
        # this into the Firefox pref ``media.peerconnection.enabled=false``.
        if bool(self.driver_config.get("block_webrtc", True)):
            options["block_webrtc"] = True
        user_data_dir = str(self.driver_config.get("user_data_dir") or "").strip()
        try:
            # Use persistent_context with a temp profile when no explicit
            # user_data_dir is configured. We own this directory, not Camoucat:
            # its context manager closes the process but preserves profiles.
            import tempfile

            if not user_data_dir:
                self._owned_profile = tempfile.mkdtemp(prefix="camoucat_reg_")
            tmp_profile = user_data_dir or self._owned_profile
            options["persistent_context"] = True
            options["user_data_dir"] = tmp_profile
            # See the MOZ_DISABLE_CONTENT_SANDBOX note above: without it every
            # new_page() call hangs forever on affected hosts.
            options["env"] = camoucat_launch_env(self.driver_config)
            # GeoIP is deliberately disabled for bridged proxies: the bridge
            # is a local SOCKS5 endpoint, so geolocating the proxy IP is
            # meaningless (locale/timezone fall back to the configured values
            # instead). Camoucat still fires its "pass geoip=True" LeakWarning
            # for proxy+geoip=False, a known false positive for this design —
            # silence it here rather than in the global warnings filters.
            launch_warnings = warnings.catch_warnings() if browser_proxy and not geoip else contextlib.nullcontext()
            with launch_warnings:
                if browser_proxy and not geoip:
                    warnings.filterwarnings("ignore", message=".*geoip=True.*")
                self._camoucat_ctx = Camoucat(**options)
                self.context = self._camoucat_ctx.__enter__()
            self._persistent = True
            self.browser = getattr(self.context, "browser", None) or self.context
            pages = list(getattr(self.context, "pages", []) or [])
            self.page = pages[0] if pages else self.context.new_page()
            # Camoucat's ``__enter__`` returns a ``Browser``; the timeout setter
            # lives on the context Playwright creates for it.
            set_default_timeout = getattr(self.context, "set_default_timeout", None)
            if callable(set_default_timeout):
                set_default_timeout(self.timeout_ms)
            # Camoucat is a C++-level anti-detect Firefox build: applying
            # Chrome-targeted playwright-stealth init scripts injects
            # ``window.chrome`` and ``navigator.vendor='Google Inc.'``, which
            # creates an immediate Firefox/Chrome contradiction.
            self.stealth_status = {"playwright_stealth": False, "reason": "skipped_for_camoucat"}
            self._attach_data_saver(bridge=proxy_bridge)
            self._launch_succeeded = True
            return self
        except BrowserRegistrationError:
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise BrowserRegistrationError("camoucat_launch_failed", f"{type(exc).__name__}: {exc}") from exc

    @staticmethod
    def _bridged_geo_locale_timezone(
        raw_proxy: str,
        configured_locale: str,
        configured_timezone: str,
        locale: str,
        timezone: str,
    ) -> tuple[str, str]:
        """Align a bridged Camoucat launch with the egress we already measured.

        Camoucat's own GeoIP is meaningless behind a local SOCKS5 bridge (it
        sees ``127.0.0.1``), so a bridged launch has to be told where it exits.
        The orchestrator normally supplies that via ``self.locale``, but a
        session built directly (CLI, scripts, tests, the browser pool) has no
        such alignment and would silently launch ``en-US`` on any egress.

        Reads the shared resolver's cache only -- a browser launch must never
        block on or fail because of a geo probe. When nothing has been measured
        the caller's values stand.
        """
        try:
            from ...browser import fingerprint_pool as bfp
            from ...geo import shared_geo_resolver

            measured = shared_geo_resolver().cached(raw_proxy)
        except Exception:
            return locale, timezone
        if measured is None or not measured.known:
            return locale, timezone
        profile = bfp.BROWSER_LOCALE_PROFILES.get(bfp.locale_profile_key_from_geo(measured.to_dict())) or {}
        if not configured_locale:
            language = str(profile.get("navigator_language") or "")
            if language:
                locale = language
        if not configured_timezone:
            tz = str(measured.timezone or profile.get("timezone_iana") or "")
            if tz:
                timezone = tz
        return locale, timezone

    def close(self) -> None:
        keep_open = self._launch_succeeded and bool(self.driver_config.get("keep_browser_open", False))
        if keep_open:
            # Exiting the camoucat context manager would kill the browser the
            # operator explicitly asked to keep, so the process and its temp
            # profile directory stay alive by design -- but visibly.
            logger.warning(
                "camoucat keep_browser_open=True: browser and temp profile "
                "left running for operator inspection; close it manually to "
                "free the process, driver handle and profile directory"
            )
            self.page = None
            self.context = None
            self.browser = None
            self._playwright = None
            return
        # Properly exit the Camoucat context manager so the browser process
        # and temp profile are cleaned up.  Without this, residual processes
        # prevent subsequent launches within the same batch.
        if self._camoucat_ctx is not None:
            try:
                self._camoucat_ctx.__exit__(None, None, None)
            except Exception as exc:
                logger.debug("managed browser session cleanup ignored: %s", exc)
            self._camoucat_ctx = None
        # Close the proxy bridge if one was started.
        if self._proxy_bridge_closer is not None:
            try:
                self._proxy_bridge_closer()
            except Exception as exc:
                logger.debug("managed browser session cleanup ignored: %s", exc)
            self._proxy_bridge_closer = None
        super().close()
        self._launch_succeeded = False
        if self._owned_profile is not None:
            try:
                shutil.rmtree(self._owned_profile)
            except FileNotFoundError:
                self._owned_profile = None
            except OSError as exc:
                # Keep ownership so a later close can retry a Windows file lock.
                logger.warning("camoucat temporary profile cleanup failed: %s", type(exc).__name__)
            else:
                self._owned_profile = None


class RoxyBrowserSession(ConnectedPlaywrightSession):
    def __init__(self, *, config: Mapping[str, Any], **kwargs: Any) -> None:
        super().__init__(data_saver_config=config, **kwargs)
        self.driver_config = _driver_config(config, "roxy")
        self.api_base = ""
        self.profile_id = ""
        self.created_profile = False
        self.debugger_address = ""

    def _headers(self) -> dict[str, str]:
        token = str(self.driver_config.get("api_token") or "").strip()
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if token:
            headers.update({"token": token, "Authorization": f"Bearer {token}"})
        return headers

    def _path(self, key: str, default: str) -> str:
        raw = str(self.driver_config.get(key) or default)
        try:
            return raw.format(profile_id=self.profile_id, dir_id=self.profile_id)
        except (KeyError, IndexError, ValueError):
            return raw

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        normalized_method = str(method or "GET").upper()
        create_request = str(path or "").rstrip("/").endswith("/create")
        attempts = 1 if create_request else max(1, int(self.driver_config.get("api_retries") or 3))
        raw_delay = self.driver_config.get("api_retry_delay_seconds")
        retry_delay = max(0.0, float(raw_delay if raw_delay is not None else 1))
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                request_kwargs: dict[str, Any] = {
                    "headers": self._headers(),
                    "timeout": min(60, max(10, self.timeout_ms // 1000)),
                }
                if normalized_method == "GET":
                    if body:
                        request_kwargs["params"] = body
                else:
                    request_kwargs["json"] = body
                response = curl_requests.request(
                    # curl_cffi types ``method`` as a Literal union; callers pass
                    # an arbitrary upper-cased str, which the library accepts.
                    normalized_method,  # pyright: ignore[reportArgumentType]
                    urljoin(self.api_base.rstrip("/") + "/", path.lstrip("/")),
                    **request_kwargs,
                )
                try:
                    data = response.json()
                except Exception:
                    data = {"raw": str(response.text or "")[:500]}
                if int(response.status_code or 0) >= 400:
                    raise BrowserRegistrationError("roxy_api_error", f"http_{response.status_code}")
                if isinstance(data, Mapping):
                    code = data.get("code")
                    normalized_code = str(code).strip().lower() if code is not None else ""
                    if (
                        normalized_code
                        and normalized_code not in {"0", "200", "ok", "success"}
                        and data.get("ok") is not True
                        and data.get("success") is not True
                    ):
                        raise BrowserRegistrationError("roxy_api_error", "response_code_invalid")
                    if data.get("ok") is False and data.get("success") is not True:
                        raise BrowserRegistrationError("roxy_api_error", "response_not_ok")
                    if data.get("success") is False and data.get("ok") is not True:
                        raise BrowserRegistrationError("roxy_api_error", "response_not_success")
                    return dict(data)
                return {}
            except Exception as exc:
                last_error = exc
                if attempt + 1 >= attempts or not _roxy_retryable(exc):
                    raise
                time.sleep(retry_delay * (attempt + 1))
        raise last_error or BrowserRegistrationError("roxy_api_error", "request_failed")

    def _proxy_info(self) -> dict[str, Any] | None:
        value = normalize_proxy_url(self.proxy)
        if not value:
            return None
        parsed = urlsplit(value)
        if not parsed.hostname or not parsed.port:
            return None
        protocol = "SOCKS5" if parsed.scheme.startswith("socks5") else parsed.scheme.upper()
        result: dict[str, Any] = {
            "moduleId": 0,
            "proxyMethod": "custom",
            "proxyCategory": protocol,
            "ipType": "IPV4",
            "protocol": protocol,
            "host": parsed.hostname,
            "port": str(parsed.port),
        }
        if parsed.username:
            result["proxyUserName"] = unquote(parsed.username)
        if parsed.password:
            result["proxyPassword"] = unquote(parsed.password)
        return result

    def __enter__(self):
        # Default matches config.json's roxy.api_base (50000); 50100 was wrong
        # and would silently point at a dead port whenever api_base is absent.
        self.api_base = str(self.driver_config.get("api_base") or "http://127.0.0.1:50000").rstrip("/")
        workspace_id = _require(self.driver_config.get("workspace_id"), "roxy_workspace_id_missing")
        self.profile_id = str(self.driver_config.get("profile_id") or "").strip()
        if not self.profile_id:
            payload: dict[str, Any] = {
                "workspaceId": int(workspace_id) if workspace_id.isdigit() else workspace_id,
                "name": f"gpt-register-{int(time.time() * 1000)}-{random.randrange(0x10000):04x}",
                "os": random.choice(["Windows", "macOS"]),
            }
            project_id = str(self.driver_config.get("project_id") or "").strip()
            if project_id:
                payload["projectId"] = int(project_id) if project_id.isdigit() else project_id
            proxy_info = self._proxy_info()
            if proxy_info:
                payload["proxyInfo"] = proxy_info
            create_method = str(self.driver_config.get("create_method") or "POST").upper()
            create_path = self._path("create_path", "/browser/create")
            created = self._request(create_method, create_path, payload)
            self.profile_id = _first(
                created,
                ("id",),
                ("dirId",),
                ("dir_id",),
                ("profile_id",),
                ("profileId",),
                ("browser_id",),
                ("data", "id"),
                ("data", "dirId"),
                ("data", "dir_id"),
                ("data", "profile_id"),
                ("data", "profileId"),
                ("data", "browser_id"),
            )
            if not self.profile_id:
                raise BrowserRegistrationError("roxy_profile_create_failed")
            self.created_profile = True
        workspace_value = int(workspace_id) if workspace_id.isdigit() else workspace_id
        profile_value = int(self.profile_id) if self.profile_id.isdigit() else self.profile_id
        open_method = str(self.driver_config.get("open_method") or "POST").upper()
        open_path = self._path("open_path", "/browser/open")
        try:
            opened = self._request(
                open_method,
                open_path,
                {
                    "workspaceId": workspace_value,
                    "dirId": profile_value,
                    "args": [],
                    "forceOpen": True,
                    "headless": self.headless,
                },
            )
        except Exception:
            # __enter__ 内 open 失败：清理已建 profile，避免孤儿占满 Roxy 3/3 额度
            try:
                self.close()
            except Exception as exc:
                logger.debug("managed browser session cleanup ignored: %s", exc)
            raise
        ws_address = _first(
            opened,
            ("ws",),
            ("wsEndpoint",),
            ("ws_endpoint",),
            ("debuggerWsUrl",),
            ("data", "ws"),
            ("data", "wsEndpoint"),
            ("data", "ws_endpoint"),
            ("data", "debuggerWsUrl"),
            ("result", "ws"),
            ("result", "wsEndpoint"),
            ("result", "ws_endpoint"),
        )
        self.debugger_address = _first(
            opened,
            ("http",),
            ("debuggerAddress",),
            ("debugger_address",),
            ("debugAddress",),
            ("debugHttp",),
            ("debug_http",),
            ("debuggingPortUrl",),
            ("debugging_port_url",),
            ("remoteDebuggingAddress",),
            ("remote_debugging_address",),
            ("data", "http"),
            ("data", "debuggerAddress"),
            ("data", "debugger_address"),
            ("data", "debugAddress"),
            ("data", "debugHttp"),
            ("data", "debug_http"),
            ("data", "debuggingPortUrl"),
            ("data", "debugging_port_url"),
            ("data", "remoteDebuggingAddress"),
            ("data", "remote_debugging_address"),
            ("result", "http"),
            ("result", "debugAddress"),
            ("result", "debugHttp"),
        )
        address = ws_address or self.debugger_address
        if not address:
            raise BrowserRegistrationError("roxy_debug_address_missing")
        address = _normalize_debugger_address(address)
        try:
            self._start_playwright()
            assert self._playwright is not None
            browser = self._playwright.chromium.connect_over_cdp(address, timeout=self.timeout_ms)
            self._adopt_browser(browser)
            return self
        except BrowserRegistrationError:
            # __enter__ 内失败：清理已建 profile（close() 按 created_profile +
            # delete_profile_after_run 删除），否则孤儿占满 Roxy 3/3 额度 → 死亡螺旋
            try:
                self.close()
            except Exception as close_exc:
                logger.debug("managed browser session cleanup ignored: %s", close_exc)
            raise
        except Exception as exc:
            try:
                self.close()
            except Exception as close_exc:
                logger.debug("managed browser session cleanup ignored: %s", close_exc)
            raise BrowserRegistrationError("roxy_connect_failed", type(exc).__name__) from exc

    def close(self) -> None:
        keep_open = bool(self.driver_config.get("keep_browser_open", False))
        self._close_connection(keep_browser_open=keep_open)
        if not self.profile_id or not self.api_base or keep_open:
            return
        workspace_id = str(self.driver_config.get("workspace_id") or "").strip()
        common = {
            "workspaceId": int(workspace_id) if workspace_id.isdigit() else workspace_id,
            "dirId": int(self.profile_id) if self.profile_id.isdigit() else self.profile_id,
        }
        close_method = str(self.driver_config.get("close_method") or "POST").upper()
        close_path = self._path("close_path", "/browser/close")
        delete_method = str(self.driver_config.get("delete_method") or "POST").upper()
        delete_path = self._path("delete_path", "/browser/delete")
        # 关窗（幂等，失败忽略）。Roxy 关窗是异步的，紧接着删会 code:101 请先关闭窗口。
        try:
            self._request(close_method, close_path, common)
        except Exception as exc:
            logger.debug("managed browser session cleanup ignored: %s", exc)
        if self.created_profile and bool(self.driver_config.get("delete_profile_after_run", True)):
            payload = {"workspaceId": common["workspaceId"], "dirIds": [common["dirId"]]}
            last_err: Exception | None = None
            for attempt in range(3):
                try:
                    self._request(delete_method, delete_path, payload)
                    last_err = None
                    break
                except Exception as exc:
                    last_err = exc
                    if attempt < 2:
                        # 窗口可能尚未完全关闭 → 先再发一次 close 确保关闭，退避后重试删
                        try:
                            self._request(close_method, close_path, common)
                        except Exception as exc:
                            logger.debug("managed browser session cleanup ignored: %s", exc)
                        time.sleep(2**attempt)
            # 3 次仍失败：不抛（delete_profile_after_run 仅做清理），但必须
            # 告警——孤儿 profile 会静默累积直到占满 Roxy 额度。
            if last_err is not None:
                logger.warning(
                    "roxy profile delete failed after 3 attempts; orphan "
                    "profile %s left behind (delete_profile_after_run=true): %s",
                    self.profile_id,
                    type(last_err).__name__,
                )
        self.profile_id = ""
        self.user_id = ""


_B302_DELETE_TIMEOUT_SECONDS = 6.0
_B302_PENDING_RETRY_TIMEOUT_SECONDS = 4.0
_B302_PENDING_MAX = 32
_B302_PENDING_LOCK = threading.Lock()
_B302_HUMANIZE_MODES = frozenset({"guard", "turbo"})
_B302_DEFAULT_CHROME152_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)


def _response_request_id(data: Any, resp: Any) -> str:
    hdrs = getattr(resp, "headers", None) or {}
    return str(
        (data.get("requestId") if isinstance(data, Mapping) else "")
        or hdrs.get("X-Request-Id")
        or hdrs.get("x-request-id")
        or ""
    ).strip()


def _b302_user_agent(driver_config: Mapping[str, Any], fingerprint: Mapping[str, Any]) -> str | None:
    """Return the UA override to send (None/native by default to avoid Chromium 159 Accept/SharedWorker version inversion; pass BROWSER302_USER_AGENT=chrome152 to force 152)."""
    raw_ua = str(
        os.environ.get("BROWSER302_USER_AGENT")
        or driver_config.get("user_agent")
        or fingerprint.get("userAgent")
        or "native"
    ).strip()
    if raw_ua.lower() in {"native", "kernel", "default", ""}:
        return None
    if raw_ua.lower() in {"chrome152", "152"}:
        return _B302_DEFAULT_CHROME152_UA
    return raw_ua


class Browser302BrowserSession(ConnectedPlaywrightSession):
    """Browser302 cloud Chromium container connected over Stealth CDP.

    Uses the account's bound lane proxy (``proxyUrl``) when available so exit IP
    stays on the account's proxy slot; otherwise asks Browser302 for a country
    sticky residential exit (requires Proxy302 dynamic traffic balance).
    """

    # Remote CDP contexts belong to the cloud container; do not let the browser
    # pool close/recreate them via Browser.new_context(). Relaunch per account.
    release_account_context = None  # type: ignore[assignment]
    renew_account_context = None  # type: ignore[assignment]

    def __init__(self, *, config: Mapping[str, Any], **kwargs: Any) -> None:
        # Keep the global context.route("**/*") hook OFF by default over remote WSS
        # CDP: pausing 150-250 subresources across WAN added ~180s per session in
        # A/B runs. Opt in via browser_data_saver.enabled / BROWSER_DATA_SAVER=1.
        super().__init__(
            data_saver_config=BrowserDataSaverConfig.from_config(
                config, default_enabled=False, default_asset_cache=False
            ),
            **kwargs,
        )
        self._request_context_uses_session_egress = False
        self._config = config
        self.driver_config = _driver_config(config, "browser302")
        self._persistent = False
        self.api_base = ""
        self.api_key = ""
        self.session_id = ""
        self.last_create_request_id = ""
        self.last_delete_request_id = ""
        self.owner_takeover_url = ""
        self.live_view_url = ""

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self.api_key}",
        }

    def _lane_proxy_url(self) -> str:
        if not bool(self.driver_config.get("use_lane_proxy", True)) or not self.proxy:
            return ""
        return normalize_proxy_url(str(self.proxy).strip())

    def _build_create_payload(self) -> dict[str, Any]:
        country = str(self.driver_config.get("country") or "US").strip().upper()[:2] or "US"
        platform = str(self.driver_config.get("platform") or "general").strip().lower() or "general"
        base_group = str(self.driver_config.get("group") or "gpt-reg").strip() or "gpt-reg"
        # Each cloud container is physically isolated anyway; a per-session group
        # id keeps the console grouping honest if isolation ever changes.
        isolate_group = bool(self.driver_config.get("isolate_group_per_session", True))
        group_id = f"{base_group}-{uuid.uuid4().hex[:10]}" if isolate_group else base_group
        proxy_mode = str(self.driver_config.get("proxy_mode") or "residential").strip().lower() or "residential"
        humanize_mode = str(self.driver_config.get("humanize_mode") or "").strip().lower()
        lane_proxy = self._lane_proxy_url()

        create_payload: dict[str, Any] = {
            "country": country,
            "platform": platform,
            "group": group_id,
            "groupId": group_id,
        }
        if lane_proxy:
            create_payload["proxyUrl"] = lane_proxy
        else:
            create_payload["proxy"] = proxy_mode
        # Browser302 /api/v1/sessions defaults to non-blocking "turbo" kinematics
        # server-side; forward explicit "off" when disabled, or "guard"/"turbo" when set.
        if humanize_mode in {"off", "0", "false", "none"}:
            create_payload["humanize"] = "off"
        elif humanize_mode:
            if humanize_mode in _B302_HUMANIZE_MODES:
                create_payload["humanize"] = humanize_mode
            else:
                logger.warning(
                    "Browser302 invalid humanize_mode %r ignored (allowed: guard, turbo, off)", humanize_mode
                )
        fingerprint_cfg = self.driver_config.get("fingerprint")
        fingerprint = dict(fingerprint_cfg) if isinstance(fingerprint_cfg, Mapping) else {}
        # Server ffa40d2d no longer backfills Chrome/152 when userAgent is omitted;
        # keep the kernel's native UA (159) by default to avoid JXL/SharedWorker split.
        # Pass user_agent="chrome152" to opt back in.
        ua = _b302_user_agent(self.driver_config, fingerprint)
        if ua:
            fingerprint["userAgent"] = ua
        else:
            fingerprint.pop("userAgent", None)
        locale = str(self.driver_config.get("locale") or self.locale or "").strip()
        timezone_id = str(self.driver_config.get("timezone") or self.timezone_id or "").strip()
        if locale:
            fingerprint.setdefault("locale", locale)
        if timezone_id:
            fingerprint.setdefault("timezone", timezone_id)
        if fingerprint:
            create_payload["fingerprint"] = fingerprint
        return create_payload

    def _create_cloud_session(self, create_payload: dict[str, Any]) -> str:
        req_timeout = min(60, max(15, self.timeout_ms // 1000))
        started = time.monotonic()
        try:
            resp = curl_requests.request(  # pyright: ignore[reportArgumentType]
                "POST",
                f"{self.api_base}/api/v1/sessions",
                headers=self._headers(),
                json=create_payload,
                timeout=req_timeout,
            )
            try:
                data = resp.json() if resp.content else {}
            except ValueError:
                data = {}
        except (curl_requests.RequestsError, OSError, ValueError) as exc:
            raise BrowserRegistrationError("browser302_api_error", type(exc).__name__) from exc

        status_code = int(resp.status_code or 0)
        req_id = _response_request_id(data, resp)
        self.last_create_request_id = req_id
        cdp_url = str(data.get("cdpUrl") or "").strip() if isinstance(data, Mapping) else ""
        if status_code >= 400 or not cdp_url:
            detail = (
                str(data.get("code") or f"http_{status_code}") if isinstance(data, Mapping) else f"http_{status_code}"
            )
            if req_id:
                detail = f"{detail}:req={req_id}"
            raise BrowserRegistrationError("browser302_session_create_failed", detail)

        self.session_id = str(data.get("sessionId") or "").strip()
        self.owner_takeover_url = str(data.get("ownerTakeoverUrl") or "").strip()
        self.live_view_url = str(data.get("liveViewUrl") or "").strip()
        elapsed = time.monotonic() - started
        if elapsed >= 30.0:
            logger.warning(
                "Browser302 cloud session create slow (%.1fs, session=%s)",
                elapsed,
                self.session_id or "?",
            )
        return cdp_url

    def _adopt_browser(self, browser: Any) -> None:
        super()._adopt_browser(browser)
        # Browser302 skips JS stealth by default (_SKIPPED_PROVIDERS). A/B re-enable
        # via registration.drivers.browser302.playwright_stealth: true.
        if (
            self.driver_config.get("playwright_stealth") is True
            and self.stealth_status.get("reason") == "skipped_for_provider"
        ):
            self.stealth_status = apply_playwright_stealth(
                self.context,
                self.page,
                label="browser302-a-b",
                provider_prefix="browser302_opt_in",
            )

    def _pending_queue_path(self) -> Path:
        return runtime_dir(self._config) / "browser302_pending_deletes.json"

    def _read_pending_deletes(self) -> list[dict[str, str]]:
        try:
            raw = json.loads(self._pending_queue_path().read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        if not isinstance(raw, list):
            return []
        return [
            {"api_base": str(item["api_base"]), "session_id": str(item["session_id"])}
            for item in raw
            if isinstance(item, Mapping) and item.get("api_base") and item.get("session_id")
        ]

    def _write_pending_deletes(self, items: list[dict[str, str]]) -> None:
        path = self._pending_queue_path()
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        with contextlib.suppress(OSError):
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(items, ensure_ascii=True), encoding="utf-8")
            tmp.replace(path)

    def _record_pending_delete(self, api_base: str, session_id: str) -> None:
        # Store only non-secret identifiers; never persist api_key or proxy URLs.
        with _B302_PENDING_LOCK:
            items = [
                item
                for item in self._read_pending_deletes()
                if not (item["api_base"] == api_base and item["session_id"] == session_id)
            ]
            items.append({"api_base": api_base, "session_id": session_id})
            self._write_pending_deletes(items[-_B302_PENDING_MAX:])

    def _delete_session_request(self, api_base: str, session_id: str, timeout_seconds: float) -> tuple[bool, str]:
        delete_flag = "1" if bool(self.driver_config.get("delete_session_after_run", True)) else "0"
        try:
            resp = curl_requests.request(  # pyright: ignore[reportArgumentType]
                "DELETE",
                f"{api_base}/api/v1/sessions/{session_id}?delete={delete_flag}",
                headers=self._headers(),
                timeout=timeout_seconds,
            )
            status = int(resp.status_code or 0)
            self.last_delete_request_id = _response_request_id({}, resp)
            if status < 400 or status == 404:
                return True, "ok"
            return False, f"http_{status}"
        except (curl_requests.RequestsError, OSError, RuntimeError, ValueError) as exc:
            return False, type(exc).__name__

    def _retry_pending_deletes(self, limit: int = 2) -> None:
        """Best-effort retry of at most ``limit`` stale DELETEs for this API host."""
        with _B302_PENDING_LOCK:
            pending = [item for item in self._read_pending_deletes() if item["api_base"] == self.api_base][
                : max(0, int(limit))
            ]
        if not pending:
            return
        done: set[tuple[str, str]] = set()
        for item in pending:
            ok, _detail = self._delete_session_request(
                item["api_base"], item["session_id"], _B302_PENDING_RETRY_TIMEOUT_SECONDS
            )
            if ok:
                done.add((item["api_base"], item["session_id"]))
        if done:
            with _B302_PENDING_LOCK:
                remaining = [
                    item for item in self._read_pending_deletes() if (item["api_base"], item["session_id"]) not in done
                ]
                self._write_pending_deletes(remaining)

    def __enter__(self):
        from playwright.sync_api import Error as PlaywrightError

        self.api_base = str(self.driver_config.get("api_base") or "https://app.browser302.com").rstrip("/")
        self.api_key = _require(self.driver_config.get("api_key"), "browser302_api_key_missing")
        self._retry_pending_deletes()
        cdp_url = self._create_cloud_session(self._build_create_payload())
        try:
            self._start_playwright()
            assert self._playwright is not None
            # Never log cdp_url: Browser302 embeds the API key in its WSS path.
            browser = self._playwright.chromium.connect_over_cdp(cdp_url, timeout=self.timeout_ms)
            self._adopt_browser(browser)
        except (PlaywrightError, OSError, RuntimeError) as exc:
            self.close()
            if isinstance(exc, BrowserRegistrationError):
                raise
            raise BrowserRegistrationError("browser302_connect_failed", type(exc).__name__) from exc
        logger.info(
            "Browser302 cloud session ready (%s); manual takeover URL: %s",
            self.session_id,
            self.owner_takeover_url or "unavailable",
        )
        return self

    def close(self) -> None:
        keep_open = bool(self.driver_config.get("keep_browser_open", False))
        self._close_connection(keep_browser_open=keep_open)
        session_id = self.session_id
        self.session_id = ""
        if not session_id or not self.api_base or not self.api_key or keep_open:
            return
        ok, detail = self._delete_session_request(self.api_base, session_id, _B302_DELETE_TIMEOUT_SECONDS)
        if not ok:
            logger.warning("Browser302 cloud session delete failed (%s): %s", session_id, detail)
            self._record_pending_delete(self.api_base, session_id)
