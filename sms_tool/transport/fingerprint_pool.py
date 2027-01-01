"""Protocol fingerprint pool for rotating registration identities.

Combines the browser impersonation profile (Chrome version, UA, sec-ch-ua)
with the geo profile (timezone, locale, language) into a unified
``ProtocolEnvironmentProfile``. A ``FingerprintPool`` uses weighted-random
family selection by default; deterministic round-robin remains available for
tests and explicitly deterministic operators.

The pool reads from the existing ``auth_headers`` profile tables so the
canonical fingerprint definitions remain in one place.  This module adds:
- formal ``ProtocolEnvironmentProfile`` with ``validate()``
- thread-safe weighted ``FingerprintPool`` (with opt-in round-robin mode)
- integration seam for ``registration_handlers``
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import threading
import time
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any

from .auth_headers import _device_seed, fingerprint_profile_weights
from ..geo import ProxyGeo
from ..geo.profiles import geo_profile, market_timezone

logger = logging.getLogger(__name__)

# Returned when geo resolution is unavailable entirely; the caller then keeps
# the profile's own defaults.
_EMPTY_GEO = ProxyGeo()

#: ``allowed_countries`` mismatch warnings are time-rate-limited rather than
#: once-per-pool: a long batch alternating good and bad exits used to warn once
#: and then stay silent about every later mismatch.
_ALLOWED_WARN_INTERVAL_SECONDS = 300.0


@dataclass(frozen=True)
class ProtocolEnvironmentProfile:
    """A complete protocol registration fingerprint.

    Combines browser impersonation, user-agent, sec-ch-ua headers, and
    geo-specific timezone/locale into a single identity that can be
    applied to a protocol registration session.
    """

    name: str
    impersonate: str
    user_agent: str
    sec_ch_ua: str
    sec_ch_ua_mobile: str = "?0"
    sec_ch_ua_platform: str = '"Windows"'
    timezone: str = "America/New_York"
    lang: str = "en-US"
    lang_full: str = "en-US,en;q=0.9"
    country: str = "US"

    def validate(self) -> list[str]:
        """Return a list of validation errors (empty if valid)."""
        errors: list[str] = []
        if not self.name.strip():
            errors.append("name must not be blank")
        if not self.impersonate.strip():
            errors.append("impersonate must not be blank")
        if not self.user_agent.strip():
            errors.append("user_agent must not be blank")
        # sec_ch_ua is intentionally optional: Firefox emits no Sec-CH-UA client
        # hints, so a blank value is valid for Firefox-family profiles.
        if not self.timezone.strip():
            errors.append("timezone must not be blank")
        if not self.lang.strip():
            errors.append("lang must not be blank")
        return errors

    @property
    def headers(self) -> dict[str, str]:
        """Return the sec-ch-ua headers for this profile."""
        return {
            "sec-ch-ua": self.sec_ch_ua,
            "sec-ch-ua-mobile": self.sec_ch_ua_mobile,
            "sec-ch-ua-platform": self.sec_ch_ua_platform,
            "accept-language": self.lang_full,
        }


def _build_profiles(*, include_legacy: bool = False) -> list[ProtocolEnvironmentProfile]:
    """Build validated profiles from the auth_headers profile tables."""
    from .auth_headers import (
        AUTH_FINGERPRINT_PROFILES,
        _LEGACY_DEFAULT_ROTATION_EXCLUDED,
        supported_profile_names,
    )

    all_profiles: list[ProtocolEnvironmentProfile] = []
    active_profiles: list[ProtocolEnvironmentProfile] = []
    try:
        supported = supported_profile_names() or set(AUTH_FINGERPRINT_PROFILES)
    except Exception:
        supported = set(AUTH_FINGERPRINT_PROFILES)
    # The canonical profile key must stay separate from geo.  Geo is bound at
    # selection time from the account's proxy affinity (see ``_with_geo``), so
    # the only hard-coded value here is the DEFAULT geo used when no proxy is
    # supplied at all -- it is overridden on every ``next(proxy)`` call.
    geo_key = "US"
    geo = geo_profile(geo_key) or {}
    for browser_name, browser_cfg in AUTH_FINGERPRINT_PROFILES.items():
        if browser_name not in supported:
            continue
        profile = ProtocolEnvironmentProfile(
            name=browser_name,
            impersonate=str(browser_cfg.get("impersonate") or browser_name),
            user_agent=str(browser_cfg.get("user_agent") or ""),
            sec_ch_ua=str(browser_cfg.get("sec_ch_ua") or ""),
            sec_ch_ua_mobile=str(browser_cfg.get("sec_ch_ua_mobile") or "?0"),
            sec_ch_ua_platform=str(browser_cfg.get("sec_ch_ua_platform") or '"Windows"'),
            timezone=str(geo.get("timezone") or "America/New_York"),
            lang=str(geo.get("lang") or "en-US"),
            lang_full=str(geo.get("lang_full") or "en-US,en;q=0.9"),
            country=geo_key,
        )
        if not profile.validate():
            all_profiles.append(profile)
            if browser_name not in _LEGACY_DEFAULT_ROTATION_EXCLUDED:
                active_profiles.append(profile)
    if include_legacy or not active_profiles:
        return all_profiles
    return active_profiles


class FingerprintPool:
    """Thread-safe weighted pool of protocol fingerprint profiles.

    Usage::

        pool = FingerprintPool.from_config(config)
        profile = pool.next()
        headers = profile.apply_to(base_headers)
    """

    def __init__(
        self,
        profiles: list[ProtocolEnvironmentProfile] | None = None,
        mode: str | None = None,
        verify_hint: bool = False,
        measure_asn: bool = False,
    ) -> None:
        self._profiles = profiles if profiles is not None else _build_profiles()
        lookup_source = self._profiles if profiles is not None else _build_profiles(include_legacy=True)
        self._lookup_profiles = {p.name: p for p in lookup_source}
        for p in self._profiles:
            self._lookup_profiles.setdefault(p.name, p)
        self._index = 0
        self._lock = threading.Lock()
        # P0-2: selection strategy. "round_robin" keeps the old deterministic
        # order (used by tests that need a fixed sequence); anything else
        # (including the default "random") draws weighted-random by browser
        # family so consecutive accounts don't share a predictable fingerprint.
        self._mode = (mode or "random").strip().lower()
        # Off by default on purpose: the credential's region token is free and
        # is trusted as-is, so turning this on costs one probe round-trip per
        # selection. It exists to *validate* a newly added egress -- a provider
        # that silently ignores the retargeted country code would otherwise bind
        # a claimed-region fingerprint to a different real exit.
        self._verify_hint = bool(verify_hint)
        # ASN allocation is opt-in; when it is on, a curated country hint is no
        # longer enough -- the ledger needs the measured ASN, which only the geo
        # probe returns. The shared resolver caches per proxy, so this is one
        # probe per exit per process, not one per account.
        self._measure_asn = bool(measure_asn)
        if self._mode == "round_robin" or not self._profiles:
            self._weights = None
        else:
            try:
                name_weights = fingerprint_profile_weights([p.name for p in self._profiles])
                self._weights = [float(name_weights.get(p.name, 1.0)) for p in self._profiles]
            except Exception:
                self._weights = None
        # Country allow-list enforced per selection (see ``next``), not at
        # construction: every built profile carries the placeholder country
        # "US" because real geo binds at ``_with_geo`` time from the proxy.
        self._allowed_countries: frozenset[str] = frozenset()
        self._allowed_warned_at = float("-inf")

    @classmethod
    def from_config(cls, config: Mapping[str, Any] | None = None) -> "FingerprintPool":
        """Create a pool, optionally filtering by config settings."""
        registration = config.get("registration", {}) if isinstance(config, Mapping) else {}
        fp_cfg = registration.get("fingerprint_pool", {}) if isinstance(registration, Mapping) else {}
        mode = fp_cfg.get("mode") if isinstance(fp_cfg, Mapping) else None
        proxy_cfg = config.get("proxy", {}) if isinstance(config, Mapping) else {}
        allocation = proxy_cfg.get("asn_allocation") if isinstance(proxy_cfg, Mapping) else {}
        measure_asn = bool(allocation.get("enabled")) if isinstance(allocation, Mapping) else False
        # ``verify_hint`` defaults **on** for the config path: the measured exit
        # is what the server compares against, and the shared resolver caches the
        # answer per proxy. An operator who knows the provider honours its region
        # token can turn it off explicitly to save one probe per exit.
        verify_hint = bool(fp_cfg.get("verify_hint", True)) if isinstance(fp_cfg, Mapping) else True
        pool = cls(mode=mode, verify_hint=verify_hint, measure_asn=measure_asn)
        if not isinstance(fp_cfg, Mapping):
            return pool
        # ``allowed_countries`` narrows the geo-bound selection in ``next``.
        # Filtering the built profiles here used to empty the pool silently:
        # every profile carries the placeholder country "US" at build time, so
        # ``allowed_countries: ["VN"]`` fell back to the default profile.
        allowed_countries = fp_cfg.get("allowed_countries")
        if isinstance(allowed_countries, (list, tuple)) and allowed_countries:
            pool._allowed_countries = frozenset(str(c).strip().upper() for c in allowed_countries if str(c).strip())
        return pool

    def _with_geo(self, profile: "ProtocolEnvironmentProfile", proxy: str | None) -> "ProtocolEnvironmentProfile":
        """Override a profile's locale/timezone to match the proxy egress.

        Without a proxy the profile keeps its default (US) geo; when a proxy is
        supplied the real exit country drives the timezone/lang so the protocol
        fingerprint stays consistent with the registration egress instead of
        being hard-coded to US.
        """
        if not proxy:
            return profile
        try:
            from ..proxy.entry import infer_proxy_country
        except Exception:
            return profile
        hint = ""
        try:
            hint = str(infer_proxy_country(proxy) or "").strip().upper()
        except Exception:
            hint = ""
        # Only ask for a JSON timezone probe when the curated 50-market table
        # cannot answer or ASN measurement is explicitly enabled. When
        # ``verify_hint=True`` on a curated market (e.g. JP/US/DE/VN), Cloudflare's
        # plain-text ``cdn-cgi/trace`` (~0.3s) confirms the real exit country
        # without stalling 6-16s on rate-limited JSON geo APIs.
        resolved = self._resolve_geo(
            proxy,
            hint,
            need_timezone=geo_profile(hint) is None or self._measure_asn,
        )
        country = resolved.country
        geo = geo_profile(country) if country else None
        if not geo and country and not resolved.timezone:
            # Rare fallback: measured exit landed outside MARKET_PROFILES, so fetch
            # the timezone now rather than falling back to the US default clock.
            resolved = self._resolve_geo(proxy, country, need_timezone=True)
            country = resolved.country or country
            geo = geo_profile(country) if country else None
        if not geo:
            # The country is real but has no curated entry (``geo_profile`` only
            # covers the markets that were wired up by hand).
            # Falling through to the profile default here is the actual bug this
            # resolver was built to kill: it hands a Brazilian exit IP a
            # US Eastern clock. Use the measured timezone when we have one and
            # keep the profile's language, which is far less observable.
            if not resolved.timezone:
                return profile
            geo = {"timezone": resolved.timezone}
        # A measured timezone always wins. Without one, a multi-timezone market
        # (US/CA/BR) used to always get the first entry -- every US account read
        # as America/New_York. Pick by the same per-account device seed that
        # drives the hardware profile, so one account stays stable across runs
        # while the pool is not collapsed onto a single clock.
        timezone = str(resolved.timezone or "").strip()
        if not timezone:
            seed = str(_device_seed() or profile.name or "fingerprint-pool")
            digest = hashlib.sha256(seed.encode("utf-8")).digest()
            rng = random.Random(int.from_bytes(digest[:8], "big"))
            timezone = str(market_timezone(country, rng) or geo.get("timezone") or profile.timezone)
        return ProtocolEnvironmentProfile(
            name=profile.name,
            impersonate=profile.impersonate,
            user_agent=profile.user_agent,
            sec_ch_ua=profile.sec_ch_ua,
            sec_ch_ua_mobile=profile.sec_ch_ua_mobile,
            sec_ch_ua_platform=profile.sec_ch_ua_platform,
            timezone=timezone,
            lang=str(geo.get("lang") or profile.lang),
            lang_full=str(geo.get("lang_full") or profile.lang_full),
            country=country,
        )

    def _resolve_geo(self, proxy: str, hint: str, need_timezone: bool):
        """Template hint first, real probe as the fallback (P0-1).

        This used to be ``infer_proxy_country(proxy)`` alone.  A proxy whose
        credential carries no region token therefore resolved to ``""`` and the
        profile kept its hard-coded US locale and clock no matter where the
        egress actually was — the "Brazilian IP, UTC clock" contradiction.  The
        shared resolver now measures the exit country in that case, and reuses
        a measurement the payment preflight already made when one exists.

        The hint still wins when present: it is free, and forcing a probe onto
        the registration hot path for proxies that already advertise their
        region would cost a round-trip per batch.  ``need_timezone`` is what a
        caller sets when the hint alone is not enough to place a clock.

        ``verify_hint`` is the deliberate exception to "the hint still wins":
        with it on, the exit is measured anyway and a disagreement is logged and
        resolved in favour of the measurement.  That is how a newly added egress
        gets validated — a provider that ignores the retargeted country code
        would otherwise look correct while binding a mismatched fingerprint.
        """
        try:
            from ..geo import shared_geo_resolver

            return shared_geo_resolver().resolve(
                proxy,
                hint=hint,
                need_timezone=need_timezone,
                verify_hint=self._verify_hint,
            )
        except Exception:
            return ProxyGeo(country=hint, source="hint") if hint else _EMPTY_GEO

    def next(self, proxy: str | None = None, seed: str | None = None) -> ProtocolEnvironmentProfile:
        """Return a weighted profile, geo-aligned to the proxy exit.

        ``seed`` (default: the bound account device seed) makes the draw
        reproducible per account, the way the browser pool's ``select(seed)``
        already is: the same account re-selected on a relogin or retry keeps its
        profile instead of drawing a new one. Without any seed the draw stays
        weighted-random so a seed-less batch still spreads across the pool.

        With ``allowed_countries`` configured, the check runs on the
        geo-bound result: a mismatch is logged (time-rate-limited) and the
        geo-bound profile is returned instead of silently degrading to the
        default profile. Redrawing cannot help: the country comes from the exit,
        so every redraw of the same proxy yields the same country
        (2026-12-28 scan X3).
        """
        if not self._profiles:
            # Fallback to a default profile. `chrome146` is the newest
            # impersonation this curl_cffi actually exposes; the previous
            # `chrome150` here was never reachable as an impersonation (see the
            # note on the profile table in auth_headers), so it could only send
            # Chrome/150 hints over a different TLS fingerprint.
            return self._with_geo(
                ProtocolEnvironmentProfile(
                    name="default",
                    impersonate="chrome146",
                    user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36",
                    sec_ch_ua='"Chromium";v="146", "Not-A.Brand";v="24", "Google Chrome";v="146"',
                ),
                proxy,
            )
        allowed = self._allowed_countries
        with self._lock:
            if self._mode == "round_robin" or not self._weights:
                profile = self._profiles[self._index % len(self._profiles)]
                self._index += 1
            else:
                draw_seed = str(seed if seed is not None else (_device_seed() or "")).strip()
                if draw_seed:
                    # Separate hash domain from the hardware/screen derivations
                    # that key on the same device seed.
                    digest = hashlib.sha256(f"{draw_seed}:fingerprint-profile".encode("utf-8")).digest()
                    rng = random.Random(int.from_bytes(digest[:8], "big"))
                    profile = rng.choices(self._profiles, weights=self._weights, k=1)[0]
                else:
                    profile = random.choices(self._profiles, weights=self._weights, k=1)[0]
        aligned = self._with_geo(profile, proxy)
        if allowed and str(aligned.country or "").upper() not in allowed:
            self._warn_allowed_mismatch(allowed, aligned)
        return aligned

    def _warn_allowed_mismatch(self, allowed: frozenset[str], aligned: ProtocolEnvironmentProfile) -> None:
        """Warn (at most once per 300 s) that the exit country is not allowed."""
        now = time.monotonic()
        if now - self._allowed_warned_at < _ALLOWED_WARN_INTERVAL_SECONDS:
            return
        self._allowed_warned_at = now
        logger.warning(
            "fingerprint_pool.allowed_countries=%s never matched the geo-bound "
            "profile country (last: %s); returning the closest profile. Check the "
            "configured countries against the actual proxy exits.",
            sorted(allowed),
            getattr(aligned, "country", ""),
        )

    def draw_name(self, *, exclude: Collection[str] = ()) -> str:
        """Pick an active profile name in-memory without running any geo probe."""
        if not self._profiles:
            return ""
        excluded = {str(item or "").strip().lower() for item in exclude if item}
        with self._lock:
            candidates = [i for i, p in enumerate(self._profiles) if p.name not in excluded]
            if not candidates:
                return ""
            if self._mode == "round_robin" or not self._weights:
                for offset in range(len(self._profiles)):
                    idx = (self._index + offset) % len(self._profiles)
                    if idx in candidates:
                        self._index = idx + 1
                        return self._profiles[idx].name
                return ""
            cand_profiles = [self._profiles[i] for i in candidates]
            cand_weights = [self._weights[i] for i in candidates]
            if sum(cand_weights) <= 0.0:
                return cand_profiles[0].name
            return random.choices(cand_profiles, weights=cand_weights, k=1)[0].name

    def select(self, name: str, proxy: str | None = None) -> ProtocolEnvironmentProfile | None:
        """Select a specific profile by name, geo-aligned to the proxy exit.

        The name is matched as-is (lower-cased and stripped).  P2-3: the old
        ``split("_", 1)[0]`` was a hold-over from a naming convention that
        never landed — profile names like ``safari18_0`` were truncated to
        ``safari18``, which never matched, so ``select`` always returned None.
        """
        canonical = str(name or "").strip().lower()
        for p in self._profiles:
            if p.name == canonical:
                return self._with_geo(p, proxy)
        legacy = self._lookup_profiles.get(canonical)
        if legacy is not None:
            return self._with_geo(legacy, proxy)
        return None

    @property
    def size(self) -> int:
        return len(self._profiles)

    @property
    def names(self) -> list[str]:
        return [p.name for p in self._profiles]


_SHARED_POOLS: dict[str, FingerprintPool] = {}
_SHARED_POOLS_LOCK = threading.Lock()


def _pool_config_key(config: Mapping[str, Any] | None) -> str:
    registration = config.get("registration", {}) if isinstance(config, Mapping) else {}
    fp_cfg = registration.get("fingerprint_pool", {}) if isinstance(registration, Mapping) else {}
    proxy_cfg = config.get("proxy", {}) if isinstance(config, Mapping) else {}
    allocation = proxy_cfg.get("asn_allocation") if isinstance(proxy_cfg, Mapping) else {}
    return json.dumps(
        {"fingerprint_pool": fp_cfg, "asn_allocation": allocation},
        sort_keys=True,
        default=str,
    )


def shared_fingerprint_pool(config: Mapping[str, Any] | None = None) -> FingerprintPool:
    """Return one process-lifetime pool for an equivalent configuration."""
    key = _pool_config_key(config)
    with _SHARED_POOLS_LOCK:
        pool = _SHARED_POOLS.get(key)
        if pool is None:
            pool = FingerprintPool.from_config(config)
            _SHARED_POOLS[key] = pool
        return pool


__all__ = [
    "FingerprintPool",
    "ProtocolEnvironmentProfile",
    "shared_fingerprint_pool",
]
