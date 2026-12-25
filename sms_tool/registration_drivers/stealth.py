"""Optional Playwright init-script hardening for browser registration sessions.

The provider browser normally owns the user-agent and client-hint profile.  The
stealth scripts therefore only cover JavaScript automation signals and leave
those provider-selected values unchanged.  The dependency is optional at
runtime so a missing package remains a normal, testable browser configuration
state rather than preventing the driver from starting.
"""

from __future__ import annotations

import logging
from typing import Any


logger = logging.getLogger(__name__)


# ``browser302`` ships C++ native fingerprint patches and 0 Runtime.enable:
# layering JS ``playwright-stealth`` hooks (and context+page double injection)
# on top adds JS wrapper surfaces and costs ~1s per session. A/B re-enable via
# ``registration.drivers.browser302.playwright_stealth: true``.
_SKIPPED_PROVIDERS = frozenset({"camoucat", "browser302"})


def build_playwright_stealth(*, label: str = "browser", provider_prefix: str = "playwright") -> Any | None:
    """Build the conservative ``playwright-stealth`` profile for Chromium drivers.

    Firefox-based anti-detect engines (``camoucat``) are intentionally skipped:
    ``playwright-stealth`` injects Chrome-only globals (``window.chrome``,
    ``navigator.vendor = 'Google Inc.'``) that contradict Firefox's C++ patches.
    ``navigator_languages`` and ``navigator_hardware_concurrency`` stay disabled
    so GeoIP-aligned locale and driver hardware settings are never overwritten.
    """
    if str(provider_prefix or "").strip().lower() in _SKIPPED_PROVIDERS:
        return None
    try:
        from playwright_stealth import Stealth
    except ImportError:
        logger.debug("[%s] playwright-stealth is unavailable; continuing without the optional init script", label)
        return None
    # Annotated ``dict[str, Any]`` on purpose: the keyword set spans bools, a
    # tuple and a None override, and playwright-stealth's own signature is what
    # validates them. Left unannotated, the inferred value type collapses to
    # ``bool`` and every override below reads as a type error.
    kwargs: dict[str, Any] = dict(
        # Keep the provider's native UA, client hints, platform, WebGL, locale,
        # and hardware concurrency so GeoIP alignment is never clobbered.
        navigator_user_agent=False,
        navigator_user_agent_data=False,
        navigator_platform=False,
        navigator_languages=False,
        navigator_hardware_concurrency=False,
        sec_ch_ua=False,
        webgl_vendor=False,
        # Patch Chromium browser automation signals only.
        chrome_runtime=True,
        chrome_app=True,
        chrome_csi=True,
        chrome_load_times=True,
        hairline=True,
        iframe_content_window=True,
        media_codecs=True,
        navigator_permissions=True,
        navigator_plugins=True,
        navigator_vendor=True,
        navigator_webdriver=True,
        error_prototype=True,
        init_scripts_only=True,
    )
    # playwright-stealth warns when disabled features still have populated
    # default overrides. Explicitly clear them when supported by the installed
    # version; retain compatibility with older releases without those kwargs.
    try:
        import inspect

        params = inspect.signature(Stealth).parameters
        for override_key in ("navigator_platform_override", "navigator_languages_override"):
            if override_key in params:
                kwargs[override_key] = None
    except Exception:
        pass
    try:
        return Stealth(**kwargs)
    except TypeError:
        kwargs.pop("navigator_platform_override", None)
        kwargs.pop("navigator_languages_override", None)
        try:
            return Stealth(**kwargs)
        except Exception as exc:
            logger.debug("[%s] could not construct playwright-stealth: %s", label, type(exc).__name__)
            return None
    except Exception as exc:
        logger.debug("[%s] could not construct playwright-stealth: %s", label, type(exc).__name__)
        return None


def apply_playwright_stealth(
    context: Any,
    page: Any | None = None,
    *,
    label: str = "browser",
    provider_prefix: str = "playwright",
) -> dict[str, Any]:
    """Apply optional init scripts to a context and its current page.

    Existing connected CDP contexts are supported.  Every failure is captured
    in status metadata because stealth must never hide the registration error
    that actually matters to the caller.
    """
    result: dict[str, Any] = {"playwright_stealth": False}
    if str(provider_prefix or "").strip().lower() in _SKIPPED_PROVIDERS:
        result["reason"] = "skipped_for_provider"
        return result
    stealth = build_playwright_stealth(label=label, provider_prefix=provider_prefix)
    if stealth is None:
        result["reason"] = "dependency_missing_or_unavailable"
        return result

    applied = False
    for target_name, target in (("context", context), ("page", page)):
        if target is None:
            continue
        try:
            stealth.apply_stealth_sync(target)
            applied = True
        except Exception as exc:
            result[f"{target_name}_error"] = type(exc).__name__
    if applied:
        result["playwright_stealth"] = True
    elif "context_error" in result or "page_error" in result:
        result["reason"] = "apply_failed"
    return result


__all__ = ["apply_playwright_stealth", "build_playwright_stealth"]
