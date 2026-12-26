from unittest.mock import Mock, patch

from sms_tool.phone import phone_proxy
from sms_tool.phone.reuse import PhonePool, PhoneSlot, complete_phone_verification_with_reuse


class TestPhoneProxyTests:
    def test_normalize_host_port_user_pass(self):
        proxy = phone_proxy.normalize_proxy_url("sg.cliproxy.io:443:user-region-JP-sid-abc-t-5:pass")
        assert proxy == "http://user-region-JP-sid-abc-t-5:pass@sg.cliproxy.io:443"

    def test_region_match_and_sid_refresh_cliproxy(self):
        base = "http://user-region-JP-sid-yuRiTaDA-t-5:pass@sg.cliproxy.io:443"
        matched = phone_proxy.match_proxy_region(base, "GB")
        assert "region-GB" in matched
        refreshed = phone_proxy.refresh_proxy_sid(matched)
        assert "region-GB" in refreshed
        assert "-sid-" in refreshed
        assert "sid-yuRiTaDA" not in refreshed

    def test_region_match_and_sid_refresh_kookeey_password(self):
        base = "http://u:pwd-JP-12345679-5m@gate-jp.kookeey.info:1000"
        matched = phone_proxy.match_proxy_region(base, "GB")
        assert "pwd-GB-12345679-5m" in matched
        refreshed = phone_proxy.refresh_proxy_sid(matched)
        assert "pwd-GB-" in refreshed
        assert "12345679" not in refreshed

    def test_phone_country_iso_uses_smsbower_mapping(self):
        assert phone_proxy.phone_country_iso("16") == "GB"
        assert phone_proxy.phone_country_iso("38") == "GH"
        assert phone_proxy.phone_country_iso("JP") == "JP"

    def test_probe_scheme_detection_falls_back_to_http(self):
        calls = []

        def fake_probe(proxy, expected_country="", use_cache=True):
            calls.append(proxy)
            if proxy.startswith(("socks5h://", "socks5://")):
                return {"ok": False, "proxy": proxy, "error": "SOCKS failed"}
            return {"ok": True, "proxy": proxy, "country_code": expected_country, "ip": "1.2.3.4"}

        with patch.object(phone_proxy, "probe_proxy", side_effect=fake_probe):
            result = phone_proxy.probe_proxy_with_scheme_detection("socks5h://u:p@h:1", "JP")
        assert result["ok"]
        assert result["proxy"] == "http://u:p@h:1"
        assert calls == ["socks5h://u:p@h:1", "socks5://u:p@h:1", "http://u:p@h:1"]

    def test_select_phone_proxy_matches_country_refreshes_sid(self):
        with (
            patch.object(
                phone_proxy,
                "phone_proxy_cfg",
                return_value={
                    "proxy_match_phone_country": True,
                    "proxy_random_sid": True,
                },
            ),
            patch.object(phone_proxy, "_configured_proxy_api_url", return_value=""),
            patch.object(
                phone_proxy, "configured_base_proxy", return_value="http://u-region-JP-sid-ABCDEFGH-t-5:p@h:1"
            ),
            patch.object(phone_proxy, "probe_proxy_with_scheme_detection") as probe,
        ):
            probe.side_effect = lambda proxy, expected_country="", use_cache=True: {
                "ok": True,
                "proxy": proxy,
                "ip": "1.2.3.4",
                "country_code": expected_country,
            }
            result = phone_proxy.select_phone_proxy(country="16")
        assert result["ok"]
        assert "region-GB" in result["proxy"]
        assert "sid-ABCDEFGH" not in result["proxy"]
        assert result["region"] == "GB"

    def test_fetch_proxy_from_api_rewrites_region_and_normalizes_ip_port(self):
        response = Mock(status_code=200, text="103.49.62.181:19001\n")
        response.raise_for_status = Mock()
        with patch.object(phone_proxy.requests, "get", return_value=response) as get:
            result = phone_proxy.fetch_proxy_from_api("https://api.example/white/api?region=JP&num=1", "GB")
        assert result["ok"]
        assert result["proxy"] == "http://103.49.62.181:19001"
        assert "region=GB" in get.call_args.args[0]

    def test_select_phone_proxy_can_use_configured_api_url(self):
        with (
            patch.object(
                phone_proxy, "_configured_proxy_api_url", return_value="https://api.example/white/api?region=JP&num=1"
            ),
            patch.object(
                phone_proxy, "fetch_proxy_from_api", return_value={"ok": True, "proxy": "http://103.49.62.181:19001"}
            ),
            patch.object(
                phone_proxy,
                "probe_proxy_with_scheme_detection",
                return_value={"ok": True, "proxy": "http://103.49.62.181:19001", "ip": "1.2.3.4", "country_code": "GB"},
            ),
        ):
            result = phone_proxy.select_phone_proxy(country="16")
        assert result["ok"]
        assert result["proxy"] == "http://103.49.62.181:19001"

    def test_local_non_payment_proxy_does_not_require_country_match(self):
        with (
            patch.object(
                phone_proxy,
                "phone_proxy_cfg",
                return_value={
                    "proxy_match_phone_country": False,
                    "proxy_random_sid": False,
                },
            ),
            patch.object(phone_proxy, "probe_proxy_with_scheme_detection") as probe,
        ):
            probe.return_value = {
                "ok": True,
                "proxy": "http://127.0.0.1:7897",
                "ip": "127.0.0.1",
                "country_code": "",
            }
            result = phone_proxy.select_phone_proxy(
                explicit_proxy="http://127.0.0.1:7897",
                country="16",
            )

        assert result["ok"]
        assert result["proxy"] == "http://127.0.0.1:7897"
        assert probe.call_args.args[1] == ""

    def test_explicit_dynamic_proxy_refreshes_sid_even_when_legacy_flag_is_false(self):
        source = "http://user-region-US-sid-ABCDEFGH-t-5:pass@proxy.example:8080"
        with (
            patch.object(
                phone_proxy,
                "phone_proxy_cfg",
                return_value={
                    "proxy_match_phone_country": False,
                    "proxy_random_sid": False,
                },
            ),
            patch.object(phone_proxy, "probe_proxy_with_scheme_detection") as probe,
        ):
            probe.side_effect = lambda proxy, expected_country="", use_cache=True: {
                "ok": True,
                "proxy": proxy,
                "ip": "1.2.3.4",
                "country_code": "",
            }
            result = phone_proxy.select_phone_proxy(source, country="12")

        assert result["ok"]
        assert "sid-ABCDEFGH" not in result["proxy"]
        assert "user-region-US-sid-" in result["proxy"]


class TestPhoneReuseProxyGateTests:
    def test_probe_cache_key_is_session_specific_for_sticky_proxies(self):
        first = phone_proxy._probe_cache_key(
            "socks5h://acct_aaaaaaaa-country-us:pw@gate.example:2000", "US"
        )
        second = phone_proxy._probe_cache_key(
            "socks5h://acct_bbbbbbbb-country-us:pw@gate.example:2000", "US"
        )
        assert first != second

    def test_provider_proxy_failure_stops_before_buying_number(self):
        pool = PhonePool(phones=[PhoneSlot(provider="smsbower", api_key="k", country="16", phone="", activation_id="")])
        session = Mock()
        with (
            patch("sms_tool.phone.provider_lifecycle._acquire_smsbower_number") as acquire,
            patch("sms_tool.phone.phone_proxy.select_phone_proxy", return_value={"ok": False, "error": "forbidden ip"}),
        ):
            result = complete_phone_verification_with_reuse(
                session, "did", "https://auth.openai.com/add-phone", pool, proxy="http://bad.proxy:8080"
            )
        assert not result["ok"]
        assert result["error"] == "phone_proxy_unavailable"
        acquire.assert_not_called()

    def test_probe_proxy_cache_persists_hashed_keys_and_redacted_proxy(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "phone_proxy_probe_cache.json"
            secret_proxy = "http://alice:PHONESECRET@gw.example:8080"
            with (
                patch.object(phone_proxy, "_cache_path", return_value=cache_file),
                patch.object(phone_proxy, "_TRANSIENT_CACHE", {}),
                patch.object(phone_proxy, "_probe_proxy_live", side_effect=RuntimeError(f"dial {secret_proxy} failed")),
            ):
                res = phone_proxy.probe_proxy(secret_proxy, "US", use_cache=True)
                cached = phone_proxy.probe_proxy(secret_proxy, "US", use_cache=True)
            assert not res["ok"]
            assert "PHONESECRET" not in res["error"]
            assert cached["cache"]
            assert cached["proxy"] == secret_proxy
            on_disk = cache_file.read_text(encoding="utf-8")
            assert "PHONESECRET" not in on_disk
            assert "alice" not in on_disk
            parsed = json.loads(on_disk)
            assert len(parsed) == 1

    def test_probe_proxy_cache_purges_legacy_plaintext_keys_and_expired_entries(self):
        import json
        import tempfile
        import time
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "phone_proxy_probe_cache.json"
            fresh_key = phone_proxy._probe_cache_key("http://u:p@fresh.example:8080", "US")
            expired_key = phone_proxy._probe_cache_key("http://u:p@old.example:8080", "US")
            legacy_key = "http://alice:LEGACYPASS@gw.example:8080|US"
            now = time.time()
            cache_file.write_text(
                json.dumps(
                    {
                        legacy_key: {"ts": now, "ok": True, "country": "US"},
                        expired_key: {"ts": now - 999999, "ok": True, "country": "US"},
                        fresh_key: {"ts": now, "ok": True, "country": "US"},
                    }
                ),
                encoding="utf-8",
            )
            with patch.object(phone_proxy, "_cache_path", return_value=cache_file):
                loaded = phone_proxy._load_probe_cache()
            assert list(loaded.keys()) == [fresh_key]
            rewritten = cache_file.read_text(encoding="utf-8")
            assert "LEGACYPASS" not in rewritten
            assert "alice" not in rewritten
            assert list(json.loads(rewritten).keys()) == [fresh_key]

    def test_probe_proxy_live_uses_cloudflare_trace_and_isolates_sticky_session_ips(self):
        import tempfile
        from pathlib import Path
        from sms_tool.geo.resolver import ProxyGeo

        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "phone_proxy_probe_cache.json"
            s1 = "socks5h://SYNTHACCT1_aaaaaaaa-country-us:pw@gate.rola.example:2000"
            s2 = "socks5h://SYNTHACCT1_bbbbbbbb-country-us:pw@gate.rola.example:2000"
            with (
                patch.object(phone_proxy, "_cache_path", return_value=cache_file),
                patch.object(phone_proxy, "_TRANSIENT_CACHE", {}),
                patch(
                    "sms_tool.geo.resolver.probe_exit_geo",
                    return_value=ProxyGeo(ip="198.51.100.42", country="US", source="probe"),
                ) as trace_mock,
            ):
                first = phone_proxy.probe_proxy(s1, "US", use_cache=True)
                same = phone_proxy.probe_proxy(s1, "US", use_cache=True)
                other = phone_proxy.probe_proxy(s2, "US", use_cache=True)

            # Each sticky session has its own cache identity; sharing the
            # gateway-level verdict would leak the first session's exit IP.
            assert trace_mock.call_count == 2
            assert first["ok"]
            assert first["ip"] == "198.51.100.42"
            assert not first["cache"]
            assert same["cache"]
            assert same["ip"] == "198.51.100.42"
            assert other["ok"]
            assert not other["cache"]
            assert other["ip"] == "198.51.100.42"
            assert other["country_code"] == "US"


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
