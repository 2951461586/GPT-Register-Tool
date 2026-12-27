"""Persistent account profile configuration, separate from process ownership."""

from typing import Any, Mapping

from ...kernel.paths import runtime_dir


_LEGACY_DRIVER_KEYS = {"camoucat": "camoufox"}


def _driver_section(drivers: Mapping[str, Any], driver: str) -> Mapping[str, Any]:
    """The driver's config, falling back to its pre-rename key (``camoufox``)."""
    value = drivers.get(driver)
    if isinstance(value, Mapping) and value:
        return value
    legacy = _LEGACY_DRIVER_KEYS.get(driver)
    fallback = drivers.get(legacy) if legacy else None
    return fallback if isinstance(fallback, Mapping) else (value or {})


def _store_driver_section(drivers: dict[str, Any], driver: str, driver_cfg: dict[str, Any]) -> None:
    """Write back to ``drivers[driver]`` without stranding a legacy sibling section.

    Previously ``_driver_section`` read settings from ``drivers.camoufox`` while
    the injectors wrote only ``max_width`` into a brand-new ``drivers.camoucat``
    block. The runtime then read ``camoucat`` (non-empty) and lost the rest of
    ``camoufox``'s settings (``humanize`` / ``locale`` / ``user_data_dir``).
    """
    legacy_key = _LEGACY_DRIVER_KEYS.get(driver)
    if legacy_key and isinstance(drivers.get(legacy_key), Mapping):
        legacy = drivers.pop(legacy_key)
        merged = dict(legacy)
        merged.update(driver_cfg)
        drivers[driver] = merged
    else:
        drivers[driver] = driver_cfg


def _browser_profile_dir(driver: str, profile_id: str, config: Mapping[str, Any] | None = None) -> str:
    safe_id = "".join(c if c.isalnum() or c in "-._" else "_" for c in str(profile_id or ""))
    if not safe_id or safe_id in {".", ".."}:
        safe_id = "default"
    return str(runtime_dir(config or {}) / "browser_profiles" / driver / safe_id)


def _inject_screen_size(
    config: Mapping[str, Any],
    driver: str,
    size: tuple[int, int] | None,
) -> Mapping[str, Any]:
    """Feed the pooled screen size into a driver that can consume it (P1-3).

    Camoucat reads ``max_width`` / ``max_height`` from its driver config; without
    this it falls back to a hardcoded 1280x900 and ``BROWSER_PROFILE_POOL`` never
    reaches it. An explicitly configured ``max_width`` / ``max_height`` always wins,
    so this can only fill in the value, never override an operator's choice.
    """
    if not size or driver != "camoucat":
        return config
    width, height = int(size[0]), int(size[1])
    if width <= 0 or height <= 0:
        return config
    mutable = dict(config)
    registration = dict(mutable.get("registration") or {})
    drivers = dict(registration.get("drivers") or {})
    driver_cfg = dict(_driver_section(drivers, driver))
    changed = False
    if not str(driver_cfg.get("max_width") or "").strip():
        driver_cfg["max_width"] = width
        changed = True
    if not str(driver_cfg.get("max_height") or "").strip():
        driver_cfg["max_height"] = height
        changed = True
    if not changed:
        return config
    _store_driver_section(drivers, driver, driver_cfg)
    registration["drivers"] = drivers
    mutable["registration"] = registration
    return mutable


def _inject_browser_profile(
    config: Mapping[str, Any],
    driver: str,
    browser_identity: Mapping[str, Any] | None,
) -> Mapping[str, Any]:
    if not browser_identity or not browser_identity.get("profile_id"):
        return config
    mutable = dict(config)
    registration = dict(mutable.get("registration") or {})
    drivers = dict(registration.get("drivers") or {})
    driver_cfg = dict(_driver_section(drivers, driver))
    # Per-account ``user_data_dir`` forces a heavyweight persistent profile that
    # is never cleaned up and defeats context-level browser reuse. Keep profiles
    # ephemeral by default (explicit ``user_data_dir`` above still wins); allow
    # opt-in via ``persist_profile_per_account: true``. Roxy profiles are created
    # per run and deleted on close by default (``delete_profile_after_run=True``).
    if (
        driver in {"camoucat", "cloak", "playwright"}
        and not str(driver_cfg.get("user_data_dir") or "").strip()
        and driver_cfg.get("persist_profile_per_account") is True
    ):
        driver_cfg["user_data_dir"] = _browser_profile_dir(driver, str(browser_identity["profile_id"]), config=mutable)
    else:
        return config
    _store_driver_section(drivers, driver, driver_cfg)
    registration["drivers"] = drivers
    mutable["registration"] = registration
    return mutable
