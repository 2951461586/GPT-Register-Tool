"""Tests for ``sms_tool.geo`` — the single-authority exit-geo resolver (P0-1).

Before this package existed exit-country detection was implemented three times
(``proxy_entry.infer_region`` / ``paypal_proxy._probe_proxy_network`` /
``browser_fingerprint_pool._query_geo_endpoints``) with three endpoint lists and
two caches that never shared an answer.  The tests below pin the behaviour that
makes the shared resolver safe to route everything through:

- the hint is free and short-circuits the probe
- a raising probe degrades to "unknown" instead of breaking registration
- a failure expires (it does not poison the process forever)
- a measurement published by one caller is reused by every other caller
"""

from __future__ import annotations

import json
import logging
import unittest
from unittest.mock import patch

from sms_tool import geo
from sms_tool.geo.resolver import (
    GEO_ENDPOINTS,
    NEGATIVE_TTL,
    POSITIVE_TTL,
    GeoResolver,
    ProxyGeo,
    normalize_geo_response,
    probe_exit_geo,
    reset_shared_geo_resolver,
)
from sms_tool.browser.fingerprint_pool import (
    build_browser_environment,
    detect_proxy_exit_geo,
)

# ``https://ipwho.is/`` answer captured 2026-09-13 through a live Philippine
# exit (``gate.rola.vip``, the second egress added the same day).  Verbatim
# except for the display-only fields (``flag``, ``readme``, coordinates) that
# ``normalize_geo_response`` never reads.  The point of keeping it here is that
# this provider puts the country **name** in ``country`` and the code in
# ``country_code`` — reading the former first made every caller see
# ``"PHILIPPINES"`` where an ISO code was expected.
IPWHO_PH_BODY = """{
    "ip": "49.144.165.95",
    "success": true,
    "type": "IPv4",
    "continent": "Asia",
    "continent_code": "AS",
    "country": "Philippines",
    "country_code": "PH",
    "region": "Calabarzon (Region IV-A)",
    "region_code": "40",
    "city": "San Pablo",
    "postal": "4000",
    "calling_code": "63",
    "capital": "Manila",
    "connection": {
        "asn": 9299,
        "org": "HOME DSL",
        "isp": "Philippine Long Distance Telephone Co.",
        "domain": "pldthome.com"
    },
    "timezone": {
        "id": "Asia/Manila",
        "abbr": "PST",
        "is_dst": false,
        "offset": 28800,
        "utc": "+08:00"
    }
}"""


class _RaisingProbe:
    """Stand-in for a probe that blows up (network down, patched test seam…)."""

    def __init__(self):
        self.calls = 0

    def __call__(self, proxy, *, timeout, endpoints, need_timezone):
        self.calls += 1
        raise RuntimeError("network down")


class _FakeProbe:
    def __init__(self, result: ProxyGeo):
        self.result = result
        self.calls = 0
        self.seen: list[str] = []

    def __call__(self, proxy, *, timeout, endpoints, need_timezone):
        self.calls += 1
        self.seen.append(proxy)
        return self.result


def _resolver(**kwargs) -> GeoResolver:
    """A resolver with caching on but TTLs long enough to be deterministic."""
    kwargs.setdefault("positive_ttl", 10_000.0)
    kwargs.setdefault("negative_ttl", 10_000.0)
    return GeoResolver(**kwargs)


class NormalizeTests(unittest.TestCase):
    def test_ipinfo_shape(self):
        geo_out = normalize_geo_response(
            {
                "ip": "1.2.3.4",
                "country": "JP",
                "region": "Tokyo",
                "city": "Shibuya",
                "timezone": "Asia/Tokyo",
                "org": "AS1 NTT",
            }
        )
        self.assertEqual(geo_out.country, "JP")
        self.assertEqual(geo_out.timezone, "Asia/Tokyo")
        self.assertEqual(geo_out.org, "AS1 NTT")

    def test_ipapi_shape_uses_country_code(self):
        geo_out = normalize_geo_response(
            {"ip": "5.6.7.8", "country_code": "de", "region": "Berlin", "timezone": "Europe/Berlin"}
        )
        self.assertEqual(geo_out.country, "DE")  # upper-cased

    def test_ipwho_shape_nested_timezone(self):
        geo_out = normalize_geo_response(
            {"ip": "9.9.9.9", "country_code": "BR", "timezone": {"id": "America/Sao_Paulo"}}
        )
        self.assertEqual(geo_out.timezone, "America/Sao_Paulo")

    def test_ipwho_connection_org(self):
        geo_out = normalize_geo_response({"country": "US", "connection": {"org": "Comcast"}})
        self.assertEqual(geo_out.org, "Comcast")

    def test_garbage_returns_empty(self):
        for bad in (None, "", [], 42, {"country": None}):
            self.assertFalse(normalize_geo_response(bad).known)

    def test_ipwho_name_in_country_does_not_beat_the_code(self):
        # The regression: ipwho.is returns country="Philippines" (a *name*)
        # and country_code="PH".  Reading `country` first put "PHILIPPINES"
        # into ProxyGeo.country, which every consumer compares against an ISO
        # code — the browser lane then silently fell back to the US locale
        # profile while keeping the measured Asia/Manila clock.
        out = normalize_geo_response(json.loads(IPWHO_PH_BODY))
        self.assertEqual(out.country, "PH")
        self.assertEqual(out.timezone, "Asia/Manila")
        self.assertEqual(out.org, "HOME DSL")
        self.assertEqual(out.city, "San Pablo")

    def test_country_name_without_a_code_is_dropped(self):
        # No code field anywhere -> the name must not be passed off as one.
        # An empty country is honest ("unknown"); "PHILIPPINES" is not.
        out = normalize_geo_response({"country": "Philippines", "timezone": "Asia/Manila"})
        self.assertEqual(out.country, "")
        self.assertTrue(out.known)  # the clock alone still makes it usable

    def test_camel_case_country_code_is_accepted(self):
        self.assertEqual(normalize_geo_response({"countryCode": "ph"}).country, "PH")

    def test_code_field_wins_over_a_name_in_country(self):
        out = normalize_geo_response({"country": "United States", "country_code": "ph"})
        self.assertEqual(out.country, "PH")

    def test_code_field_wins_over_a_two_letter_country(self):
        # This is the case that actually pins the field *order*.  The test above
        # cannot: a name in `country` is skipped by the two-letter guard no
        # matter which field is read first, so it passes under either order.
        # Here `country` is itself a valid-looking code that disagrees with
        # `country_code` — `country_code` is by definition the ISO field, so it
        # must win rather than the answer depending on the provider's whim.
        out = normalize_geo_response({"country": "US", "country_code": "PH"})
        self.assertEqual(out.country, "PH")

    def test_dropping_a_country_name_is_logged(self):
        # The original bug left no trace anywhere.  A country that is not a code
        # must now leave a line behind instead of silently degrading the locale.
        records: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        target = logging.getLogger("sms_tool.geo.resolver")
        handler = _Capture()
        target.addHandler(handler)
        try:
            normalize_geo_response({"country": "Philippines", "timezone": "Asia/Manila"})
            self.assertEqual(len(records), 1)
            self.assertEqual(records[0].levelno, logging.WARNING)
            self.assertIn("Philippines", records[0].getMessage())

            # A valid code must stay quiet — otherwise the line becomes noise
            # and stops being a signal.
            records.clear()
            normalize_geo_response({"country_code": "PH"})
            normalize_geo_response({"country": "PH"})
            self.assertEqual(records, [])
        finally:
            target.removeHandler(handler)

    def test_country_name_is_never_mistaken_for_a_code(self):
        # Anything that is not two letters must not survive as a code.  Two
        # letters that are not ISO ("UK") still pass — narrowing that needs a
        # real ISO table and is out of scope here.
        for name in ("Philippines", "Vietnam", "United States", "PHILIPPINES"):
            self.assertEqual(normalize_geo_response({"country": name}).country, "")


class TraceParsingTests(unittest.TestCase):
    def test_parses_loc_and_ip(self):
        body = "fl=123f\nip=1.2.3.4\nloc=SG\ntls=TLSv1.3\n"
        parsed = geo.resolver._parse_trace(body)
        self.assertEqual(parsed.country, "SG")
        self.assertEqual(parsed.ip, "1.2.3.4")

    def test_missing_loc_returns_empty(self):
        self.assertFalse(geo.resolver._parse_trace("ip=1.2.3.4\ntls=TLSv1.3\n").known)


class EndpointOrderTests(unittest.TestCase):
    def test_trace_endpoint_is_first(self):
        # OpenAI sits behind Cloudflare, so a success on cdn-cgi/trace doubles as
        # a reachability signal — and it is plain text, so no JSON parsing and no
        # third-party rate limit. It must stay first.
        self.assertEqual(GEO_ENDPOINTS[0][0], "https://cloudflare.com/cdn-cgi/trace")
        self.assertEqual(GEO_ENDPOINTS[0][1], "trace")

    def test_all_endpoints_declare_a_kind(self):
        for url, kind in GEO_ENDPOINTS:
            self.assertTrue(url.startswith("http"), url)
            self.assertIn(kind, {"trace", "json"})


class ResolveTests(unittest.TestCase):
    def test_hint_short_circuits_probe(self):
        # The hint is free; making it always probe would put a network
        # round-trip on the registration hot path for no reason.
        probe = _FakeProbe(ProxyGeo(country="BR", source="probe"))
        resolver = _resolver(probe=probe)
        out = resolver.resolve("http://p:1", hint="JP")
        self.assertEqual(out.country, "JP")
        self.assertEqual(probe.calls, 0)

    def test_missing_hint_probes(self):
        probe = _FakeProbe(ProxyGeo(country="BR", timezone="America/Sao_Paulo"))
        resolver = _resolver(probe=probe)
        out = resolver.resolve("http://p:1")
        self.assertEqual(out.country, "BR")
        self.assertEqual(out.timezone, "America/Sao_Paulo")
        self.assertEqual(probe.calls, 1)

    def test_need_timezone_probes_even_with_hint(self):
        # A country alone is not enough to set a browser clock.
        probe = _FakeProbe(ProxyGeo(country="JP", timezone="Asia/Tokyo"))
        resolver = _resolver(probe=probe)
        out = resolver.resolve("http://p:1", hint="JP", need_timezone=True)
        self.assertEqual(out.timezone, "Asia/Tokyo")
        self.assertEqual(probe.calls, 1)

    def test_verify_hint_lets_measurement_win_and_warns(self):
        probe = _FakeProbe(ProxyGeo(country="BR"))
        resolver = _resolver(probe=probe, verify_hint=True)
        with self.assertLogs("sms_tool.geo.resolver", level="WARNING") as captured:
            out = resolver.resolve("http://p:1", hint="JP")
        self.assertEqual(out.country, "BR")
        self.assertIn("disagrees", "\n".join(captured.output))

    def test_raising_probe_degrades_to_unknown(self):
        # Geo is advisory. A dead proxy must not break registration.
        probe = _RaisingProbe()
        resolver = _resolver(probe=probe)
        self.assertFalse(resolver.resolve("http://p:1").known)

    def test_raising_probe_falls_back_to_hint(self):
        resolver = _resolver(probe=_RaisingProbe())
        out = resolver.resolve("http://p:1", hint="JP")
        self.assertEqual(out.country, "JP")

    def test_disabled_or_no_proxy_never_probes(self):
        probe = _FakeProbe(ProxyGeo(country="BR"))
        for resolver in (_resolver(enabled=False, probe=probe), _resolver(probe=probe)):
            self.assertFalse(resolver.resolve(None).known)
            self.assertFalse(resolver.resolve("").known)
        self.assertEqual(probe.calls, 0)

    def test_positive_result_is_cached(self):
        probe = _FakeProbe(ProxyGeo(country="JP"))
        resolver = _resolver(probe=probe)
        self.assertEqual(resolver.resolve("http://p:1").country, "JP")
        self.assertEqual(resolver.resolve("http://p:1").country, "JP")
        self.assertEqual(probe.calls, 1)

    def test_cached_answer_is_labelled_cache(self):
        resolver = _resolver(probe=_FakeProbe(ProxyGeo(country="JP")))
        resolver.resolve("http://p:1")
        self.assertEqual(resolver.resolve("http://p:1").source, "cache")

    def test_failure_expires_instead_of_poisoning_the_process(self):
        # The old code cached failures permanently: one network hiccup disabled
        # geo detection for the rest of the process. NEGATIVE_TTL is the fix.
        calls: list[int] = []

        def flaky(proxy, *, timeout, endpoints, need_timezone):
            calls.append(1)
            if len(calls) == 1:
                return ProxyGeo()
            return ProxyGeo(country="JP")

        resolver = GeoResolver(probe=flaky, negative_ttl=0.0, positive_ttl=10_000.0)
        self.assertFalse(resolver.resolve("http://p:1").known)
        self.assertEqual(resolver.resolve("http://p:1").country, "JP")
        self.assertEqual(len(calls), 2)

    def test_ttl_constants_are_sane(self):
        self.assertGreater(POSITIVE_TTL, 0)
        self.assertGreater(NEGATIVE_TTL, 0)
        # A failure must never be cached as long as a success.
        self.assertLess(NEGATIVE_TTL, POSITIVE_TTL)

    def test_proxy_spellings_share_one_cache_entry(self):
        # Pools are supplied as ``host:port:user:pass`` in places; without
        # normalization every spelling re-probes.
        probe = _FakeProbe(ProxyGeo(country="JP"))
        resolver = _resolver(probe=probe)
        resolver.resolve("http://user:pw@1.2.3.4:8080")
        resolver.resolve("1.2.3.4:8080:user:pw")
        self.assertEqual(probe.calls, 1)

    def test_invalidate_drops_entry(self):
        probe = _FakeProbe(ProxyGeo(country="JP"))
        resolver = _resolver(probe=probe)
        resolver.resolve("http://p:1")
        resolver.invalidate("http://p:1")
        resolver.resolve("http://p:1")
        self.assertEqual(probe.calls, 2)

    def test_cache_stays_bounded_under_proxy_rotation(self):
        # A rotation-heavy run measures a fresh exit per account. Entries used
        # to leave only when the *same* proxy was resolved again, so every exit
        # the process ever saw stayed in memory.
        probe = _FakeProbe(ProxyGeo(country="JP"))
        resolver = _resolver(probe=probe, max_entries=3)
        for index in range(10):
            resolver.resolve(f"http://p:{index}")
        self.assertLessEqual(len(resolver._cache), 3)
        # The most recent answer is still cached: the bound must not behave
        # like "clear on every write".
        before = probe.calls
        resolver.resolve("http://p:9")
        self.assertEqual(probe.calls, before)

    def test_eviction_prefers_expired_entries_over_live_ones(self):
        # ``negative_ttl=0`` makes every unknown answer expired on arrival, so
        # the sweep has something to drop and the live entry must survive it.
        class _MixedProbe:
            def __init__(self):
                self.calls: list[str] = []

            def __call__(self, proxy, *, timeout, endpoints, need_timezone):
                self.calls.append(proxy)
                return ProxyGeo(country="JP") if "live" in proxy else ProxyGeo()

        probe = _MixedProbe()
        resolver = _resolver(probe=probe, max_entries=2, negative_ttl=0.0)
        resolver.resolve("http://stale:1")
        resolver.resolve("http://live:1")
        resolver.resolve("http://new:2")
        self.assertIn(resolver._cache_key("http://live:1"), resolver._cache)
        self.assertNotIn(resolver._cache_key("http://stale:1"), resolver._cache)
        calls = len(probe.calls)
        resolver.resolve("http://live:1")
        self.assertEqual(len(probe.calls), calls)


class RememberTests(unittest.TestCase):
    """The fix for the discarded preflight measurement."""

    def test_published_measurement_is_reused_without_probing(self):
        resolver = _resolver(probe=_RaisingProbe())
        resolver.remember("http://p:1", ProxyGeo(country="JP", timezone="Asia/Tokyo"))
        out = resolver.resolve("http://p:1")
        self.assertEqual(out.country, "JP")
        self.assertEqual(out.timezone, "Asia/Tokyo")

    def test_publish_does_not_downgrade_a_richer_answer(self):
        resolver = _resolver(probe=_FakeProbe(ProxyGeo(country="JP", timezone="Asia/Tokyo")))
        resolver.resolve("http://p:1")
        # A country-only measurement must not blank the timezone we already have.
        resolver.remember("http://p:1", ProxyGeo(country="JP"))
        self.assertEqual(resolver.resolve("http://p:1").timezone, "Asia/Tokyo")

    def test_publish_ignores_unknown_geo(self):
        resolver = _resolver(probe=_FakeProbe(ProxyGeo(country="JP")))
        resolver.remember("http://p:1", ProxyGeo())
        out = resolver.resolve("http://p:1")
        self.assertEqual(out.country, "JP")  # probe still ran -> nothing cached

    def test_publish_ignores_empty_proxy(self):
        resolver = _resolver(probe=_FakeProbe(ProxyGeo(country="JP")))
        resolver.remember("", ProxyGeo(country="BR"))
        resolver.remember(None, ProxyGeo(country="BR"))
        self.assertEqual(len(resolver._cache), 0)


class SharedResolverTests(unittest.TestCase):
    def setUp(self):
        reset_shared_geo_resolver()

    def tearDown(self):
        reset_shared_geo_resolver()

    def test_shared_resolver_is_one_instance(self):
        self.assertIs(geo.shared_geo_resolver(), geo.shared_geo_resolver())

    def test_module_helper_routes_through_shared_cache(self):
        geo.shared_geo_resolver().remember("http://p:1", ProxyGeo(country="SG"))
        self.assertEqual(geo.resolve_proxy_geo("http://p:1").country, "SG")


class CrossCallerIntegrationTests(unittest.TestCase):
    """A measurement taken by one caller is visible to the others.

    This is the whole point of P0-1: the payment preflight measures the egress
    country, and the browser fingerprint pool must reuse that answer instead of
    guessing again from the credential template.
    """

    def setUp(self):
        reset_shared_geo_resolver()

    def tearDown(self):
        reset_shared_geo_resolver()

    def test_preflight_measurement_reaches_the_browser_pool(self):
        proxy = "http://user:pw@geo.example:8080"
        geo.remember_proxy_geo(proxy, ProxyGeo(country="JP", timezone="Asia/Tokyo"))
        # The probe seam raising proves the answer came from the shared cache.
        with patch(
            "sms_tool.browser.fingerprint_pool._query_geo_endpoints",
            side_effect=AssertionError("must not probe"),
        ):
            out = detect_proxy_exit_geo(proxy)
        self.assertEqual(out["country"], "JP")
        self.assertEqual(out["timezone"], "Asia/Tokyo")

    def test_the_compatibility_geo_mirror_stays_bounded(self):
        # ``browser_fingerprint_pool._GEO_CACHE`` is a write-only compatibility
        # mirror, so without a bound it kept one dict per proxy the process had
        # ever measured.
        from sms_tool.browser import fingerprint_pool as bfp

        with patch.object(bfp, "_GEO_CACHE_LIMIT", 3):
            bfp._GEO_CACHE.clear()
            for index in range(6):
                proxy = f"http://mirror{index}.example:8080"
                geo.remember_proxy_geo(proxy, ProxyGeo(country="JP", timezone="Asia/Tokyo"))
                detect_proxy_exit_geo(proxy)
            self.assertLessEqual(len(bfp._GEO_CACHE), 3)
            bfp._GEO_CACHE.clear()

    def test_paypal_preflight_publishes_to_shared_cache(self):
        from sms_tool.paypal import proxy as paypal_proxy

        result = paypal_proxy.ProxyProbeResult(
            ok=True,
            stage="proxy",
            expected_country="JP",
            ip="1.2.3.4",
            country_code="JP",
            country="Japan",
            region="Tokyo",
        )
        paypal_proxy._publish_probe_geo("http://user:pw@geo.example:8080", result)
        self.assertEqual(
            geo.shared_geo_resolver().resolve("http://user:pw@geo.example:8080").country,
            "JP",
        )

    def test_failed_preflight_publishes_nothing(self):
        from sms_tool.paypal import proxy as paypal_proxy

        result = paypal_proxy.ProxyProbeResult(ok=False, stage="proxy", error="proxy_probe_failed:timeout")
        paypal_proxy._publish_probe_geo("http://user:pw@geo.example:8080", result)
        self.assertEqual(len(geo.shared_geo_resolver()._cache), 0)


class ProtocolPathGeoTests(unittest.TestCase):
    """The protocol path must not keep a US clock on a non-US egress.

    ``FingerprintPool._with_geo`` used to call ``infer_proxy_country`` alone.
    A proxy whose credential carries no region token resolved to ``""``, so the
    profile silently kept ``America/New_York`` + ``en-US`` — a Brazilian exit IP
    reporting a US Eastern clock.
    """

    def setUp(self):
        reset_shared_geo_resolver()

    def tearDown(self):
        reset_shared_geo_resolver()

    def _profile(self, proxy):
        from sms_tool.transport.fingerprint_pool import FingerprintPool

        return FingerprintPool.from_config({}).next(proxy)

    def test_uncurated_country_gets_the_measured_clock(self):
        # BR is not in ``_GEO_PROFILES`` (only US/CA/GB/DE/FR/JP/SG/AU are).
        proxy = "socks5h://user:pw@br.example.net:1080"
        geo.remember_proxy_geo(proxy, ProxyGeo(country="BR", timezone="America/Sao_Paulo"))
        with patch(
            "sms_tool.browser.fingerprint_pool._query_geo_endpoints",
            side_effect=AssertionError("must not probe"),
        ):
            out = self._profile(proxy)
        self.assertEqual(out.country, "BR")
        self.assertEqual(out.timezone, "America/Sao_Paulo")

    def test_unknown_geo_leaves_the_profile_alone(self):
        # Nothing measured and nothing inferred -> keep the profile defaults
        # rather than inventing a country.
        resolver = geo.shared_geo_resolver()
        resolver.enabled = False
        out = self._profile("socks5h://user:pw@x.example.net:1080")
        self.assertEqual(out.timezone, "America/New_York")

    def test_curated_country_needs_no_probe(self):
        # JP is in ``_GEO_PROFILES``, so the template hint answers it outright
        # and no measurement is paid for.
        resolver = geo.shared_geo_resolver()
        resolver.probe = _RaisingProbe()
        proxy = "http://customer-x-JP-sess1:pw@kookeey.example:8080"
        out = self._profile(proxy)
        self.assertEqual(out.country, "JP")
        self.assertEqual(out.timezone, "Asia/Tokyo")
        self.assertEqual(out.lang, "ja-JP")

    def test_no_proxy_returns_the_plain_profile(self):
        # Without an egress there is nothing to align to; the profile's own
        # (US) defaults stand.
        out = self._profile(None)
        self.assertEqual(out.country, "US")
        self.assertEqual(out.timezone, "America/New_York")
        self.assertEqual(out.lang, "en-US")


class ProbeExitGeoTests(unittest.TestCase):
    def test_no_proxy_returns_empty(self):
        self.assertFalse(probe_exit_geo(None).known)
        self.assertFalse(probe_exit_geo("").known)

    def test_trace_endpoint_wins_over_json(self):
        def fake_get(url, proxy, timeout):
            if url.endswith("/cdn-cgi/trace"):
                return 200, "ip=1.2.3.4\nloc=DE\n"
            raise AssertionError("json endpoint should not be reached")

        with patch.object(geo.resolver, "_http_get", fake_get):
            out = probe_exit_geo("http://p:1")
        self.assertEqual(out.country, "DE")

    def test_need_timezone_keeps_walking_past_country_only_answer(self):
        def fake_get(url, proxy, timeout):
            if url.endswith("/cdn-cgi/trace"):
                return 200, "ip=1.2.3.4\nloc=DE\n"
            return 200, '{"country_code":"DE","timezone":"Europe/Berlin","ip":"1.2.3.4"}'

        with patch.object(geo.resolver, "_http_get", fake_get):
            out = probe_exit_geo("http://p:1", need_timezone=True)
        self.assertEqual(out.country, "DE")
        self.assertEqual(out.timezone, "Europe/Berlin")

    def test_need_timezone_falls_back_to_country_only(self):
        def fake_get(url, proxy, timeout):
            if url.endswith("/cdn-cgi/trace"):
                return 200, "ip=1.2.3.4\nloc=DE\n"
            return 0, ""

        with patch.object(geo.resolver, "_http_get", fake_get):
            out = probe_exit_geo("http://p:1", need_timezone=True)
        self.assertEqual(out.country, "DE")
        self.assertEqual(out.timezone, "")

    def test_country_survives_a_richer_answer_that_omits_it(self):
        # The country-only trace answer is kept as `best` while the walk looks
        # for a clock.  If the richer document carries a timezone but no
        # country, the earlier country must be merged in — dropping it leaves
        # the caller with a clock and no locale, i.e. the default US English
        # next to a foreign timezone.
        def fake_get(url, proxy, timeout):
            if url.endswith("/cdn-cgi/trace"):
                return 200, "ip=1.2.3.4\nloc=PH\n"
            return 200, '{"timezone": "Asia/Manila", "ip": "1.2.3.4"}'

        with patch.object(geo.resolver, "_http_get", fake_get):
            out = probe_exit_geo("http://p:1", need_timezone=True)
        self.assertEqual(out.country, "PH")
        self.assertEqual(out.timezone, "Asia/Manila")

    def test_real_ipwho_payload_yields_the_ph_locale_profile(self):
        """End-to-end through the exact production seam, with the real body.

        ``_http_get`` is the only thing faked; the endpoint order, the walk,
        the normalizer and ``build_browser_environment`` are all the shipped
        code.  This is the assertion that would have caught the bug: with the
        name read as a code the profile came out ``us`` (en-US) while the clock
        said ``Asia/Manila``.
        """

        def fake_get(url, proxy, timeout):
            if url.endswith("/cdn-cgi/trace"):
                return 200, "fl=123f\nip=49.144.165.95\nloc=PH\ntls=TLSv1.3\n"
            if "ipwho.is" in url:
                return 200, IPWHO_PH_BODY
            raise AssertionError(f"unexpected endpoint: {url}")

        with patch.object(geo.resolver, "_http_get", fake_get):
            out = probe_exit_geo("http://p:1", need_timezone=True)
        env = build_browser_environment(out.to_dict(), {})
        self.assertEqual(env["locale_profile"], "ph")
        self.assertEqual(env["navigator_language"], "en-PH")
        self.assertEqual(env["accept_language"], "en-PH,en;q=0.9,en-US;q=0.8")
        self.assertEqual(env["timezone_iana"], "Asia/Manila")
        self.assertEqual(env["timezone_offset_minutes"], 480)
        self.assertEqual(env["geo"]["country"], "PH")

    def test_all_endpoints_failing_returns_empty(self):
        with patch.object(geo.resolver, "_http_get", lambda *a, **k: (0, "")):
            self.assertFalse(probe_exit_geo("http://p:1").known)

    def test_all_endpoints_failing_stays_quiet_at_warning_level(self):
        # A dead geo endpoint is routine (a proxy may simply block these hosts);
        # it must not spam the operator with warnings.
        logger = logging.getLogger("sms_tool.geo.resolver")
        records: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = _Capture()
        previous_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        try:
            with patch.object(geo.resolver, "_http_get", lambda *a, **k: (0, "")):
                self.assertFalse(probe_exit_geo("http://p:1").known)
        finally:
            logger.removeHandler(handler)
            logger.setLevel(previous_level)
        loud = [r for r in records if r.levelno >= logging.WARNING]
        self.assertFalse(loud, f"routine geo miss must not warn, got: {loud}")


if __name__ == "__main__":
    unittest.main()


def test_hintless_rotated_sticky_sessions_reuse_the_gateway_memo() -> None:
    """2026-12-28 scan X2.

    Without a country token in the credential, the full-URL cache key changed on
    every rotation, so each attempt re-ran the whole probe list. The
    session-stripped gateway memo now answers country+timezone (never the exit
    IP) for a short TTL.
    """
    from sms_tool.geo.resolver import GeoResolver, ProxyGeo

    probed: list[str] = []

    def probe(key, **_kwargs):
        probed.append(key)
        return ProxyGeo(ip="1.2.3.4", country="US", timezone="America/New_York", source="probe")

    resolver = GeoResolver(probe=probe)
    p1 = "socks5://user-demo-sess-111111-sessTime-10:pw@gate.example:8668"
    p2 = "socks5://user-demo-sess-222222-sessTime-10:pw@gate.example:8668"
    assert resolver._cache_key(p1, gateway=True) == resolver._cache_key(p2, gateway=True)

    first = resolver.resolve(p1, hint="", need_timezone=True)
    second = resolver.resolve(p2, hint="", need_timezone=True)
    assert first.country == "US" and first.timezone == "America/New_York"
    assert second.country == "US" and second.timezone == "America/New_York"
    assert second.source == "cache"
    # The gateway memo must not carry the first session's exit IP.
    assert second.ip == ""
    assert len(probed) == 1


def test_country_hint_mismatch_still_probes_every_rotation_with_a_clock_needed() -> None:
    """The hintless gateway memo must not suppress a mismatching country hint."""
    from sms_tool.geo.resolver import GeoResolver, ProxyGeo

    probed: list[str] = []

    def probe(key, **_kwargs):
        probed.append(key)
        return ProxyGeo(ip="5.6.7.8", country="DE", timezone="Europe/Berlin", source="probe")

    resolver = GeoResolver(probe=probe)
    p1 = "socks5://user-demo-region-us-sess-111111-sessTime-10:pw@gate-us.example:8668"
    p2 = "socks5://user-demo-region-us-sess-222222-sessTime-10:pw@gate-us.example:8668"
    first = resolver.resolve(p1, hint="US", verify_hint=True, need_timezone=True)
    second = resolver.resolve(p2, hint="US", verify_hint=True, need_timezone=True)
    assert first.country == "DE" and second.country == "DE"
    assert len(probed) == 2
