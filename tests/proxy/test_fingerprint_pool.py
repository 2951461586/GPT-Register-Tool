"""allowed_countries must narrow the geo-bound selection, not empty the pool.

Every built profile carries the placeholder country "US" (geo binds at
``_with_geo`` time from the proxy exit), so the old construction-time filter
turned ``allowed_countries: ["VN"]`` into an empty pool and a silent default
profile. The check now runs on the geo-bound result in ``next()``.
"""

import dataclasses

from sms_tool.transport.fingerprint_pool import FingerprintPool


def _pool(**fp_cfg):
    return FingerprintPool.from_config({"registration": {"fingerprint_pool": fp_cfg}})


def test_allowed_countries_does_not_empty_the_pool():
    pool = _pool(allowed_countries=["VN"])
    assert pool.size > 1


def test_allowed_countries_accepts_matching_geo_bound_selection(monkeypatch):
    pool = _pool(allowed_countries=["VN"])
    monkeypatch.setattr(
        pool,
        "_with_geo",
        lambda profile, proxy: dataclasses.replace(profile, country="VN"),
    )
    assert pool.next(proxy="socks5://vn-exit:1080").country == "VN"


def test_allowed_countries_falls_back_to_closest_mismatch(monkeypatch):
    pool = _pool(allowed_countries=["VN"])
    monkeypatch.setattr(
        pool,
        "_with_geo",
        lambda profile, proxy: dataclasses.replace(profile, country="US"),
    )
    profile = pool.next(proxy="socks5://us-exit:1080")
    # Closest-mismatch fallback (never the implicit default profile), and the
    # pool still surfaces the real geo instead of an empty-pool placeholder.
    assert profile.country == "US"


def test_without_allowed_countries_single_draw_unchanged(monkeypatch):
    pool = _pool()
    draws = []
    monkeypatch.setattr(
        pool,
        "_with_geo",
        lambda profile, proxy: profile,
    )
    for _ in range(2):
        draws.append(pool.next())
    assert all(p.country == "US" for p in draws)


def test_a_multi_timezone_market_is_seeded_by_the_device():
    from sms_tool.transport.auth_headers import set_fingerprint_device
    from sms_tool.geo.profiles import MARKET_PROFILES

    pool = FingerprintPool(mode="round_robin", verify_hint=False)
    proxy = "http://user-region-US-sid-a:pass@us.example:8080"
    valid = {iana for iana, _ in MARKET_PROFILES["US"]["timezones"]}

    set_fingerprint_device("device-a")
    first = pool.next(proxy)
    set_fingerprint_device("device-a")
    again = pool.next(proxy)
    assert first.timezone == again.timezone
    assert first.timezone in valid

    set_fingerprint_device("device-b")
    other = pool.next(proxy)
    assert other.timezone in valid


def test_legacy_2024_profiles_are_zero_weighted_and_excluded_from_pool_draws():
    from sms_tool.transport.auth_headers import (
        AUTH_FINGERPRINT_PROFILES,
        _LEGACY_DEFAULT_ROTATION_EXCLUDED,
        fingerprint_profile_weights,
    )

    weights = fingerprint_profile_weights(list(AUTH_FINGERPRINT_PROFILES))
    for legacy in _LEGACY_DEFAULT_ROTATION_EXCLUDED:
        assert weights[legacy] == 0.0
    assert any(w > 0.0 for w in weights.values())

    pool = FingerprintPool(mode="round_robin", verify_hint=False)
    assert not (_LEGACY_DEFAULT_ROTATION_EXCLUDED & set(pool.names))
    drawn = {pool.draw_name() for _ in range(pool.size)}
    assert not (_LEGACY_DEFAULT_ROTATION_EXCLUDED & drawn)
    # Persisted legacy accounts remain addressable by explicit name lookup.
    assert pool.select("chrome136") is not None
    assert pool.select("safari17_0") is not None


def test_allowed_countries_mismatch_draws_once_and_warns_rate_limited(monkeypatch):
    """2026-12-28 scan X3.

    Country comes from the exit, so redrawing could never match: the old loop
    burned up to 8 ``_with_geo`` calls per selection and then stayed silent after
    the first warning.
    """
    pool = _pool(allowed_countries=["VN"])
    draws = []
    real_with_geo = pool._with_geo

    def counting_with_geo(profile, proxy):
        draws.append(profile.name)
        return dataclasses.replace(real_with_geo(profile, proxy), country="US")

    monkeypatch.setattr(pool, "_with_geo", counting_with_geo)
    warnings = []
    monkeypatch.setattr(
        "sms_tool.transport.fingerprint_pool.logger.warning",
        lambda *args, **kwargs: warnings.append(args),
    )

    assert pool.next(proxy="socks5://us-exit:1080").country == "US"
    assert len(draws) == 1
    assert len(warnings) == 1

    # Second mismatch inside the 300 s window: still one draw, no second warning.
    assert pool.next(proxy="socks5://us-exit:1080").country == "US"
    assert len(draws) == 2
    assert len(warnings) == 1

    monkeypatch.setattr("sms_tool.transport.fingerprint_pool._ALLOWED_WARN_INTERVAL_SECONDS", 0.0)
    assert pool.next(proxy="socks5://us-exit:1080").country == "US"
    assert len(warnings) == 2


def test_the_same_seed_always_draws_the_same_profile():
    """A relogin/retry for one account must not change its profile."""
    pool = _pool()
    first = pool.next(seed="account-device-seed").name
    for _ in range(20):
        assert pool.next(seed="account-device-seed").name == first


def test_the_bound_device_seed_is_used_when_none_is_passed(monkeypatch):
    import sms_tool.transport.fingerprint_pool as module

    pool = _pool()
    monkeypatch.setattr(module, "_device_seed", lambda: "bound-seed-1")
    first = pool.next().name
    for _ in range(20):
        assert pool.next().name == first


def test_different_seeds_still_spread_across_the_pool():
    pool = _pool()
    seen = {pool.next(seed=f"device-{index}").name for index in range(40)}
    assert len(seen) > 1
