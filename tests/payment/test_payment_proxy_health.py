"""Tests for the shared proxy health/geo cache and PayPal country catalog."""

import json
import time

from sms_tool.paypal import proxy as paypal_proxy
from sms_tool.paypal.proxy import (
    PayPalProxyState,
    ProxyProbeResult,
    probe_proxy,
    select_proxy_from_pool,
)


def test_probe_cache_serves_second_selection_without_network(tmp_path, monkeypatch):
    state = PayPalProxyState(tmp_path / "state.json", probe_cache_ttl_seconds=600)
    calls = []

    def fake_net(value, expected, stage, timeout):
        calls.append(value)
        return ProxyProbeResult(
            ok=True,
            stage=stage,
            expected_country=expected,
            ip="1.2.3.4",
            country_code=expected or "US",
            country="X",
        )

    monkeypatch.setattr(paypal_proxy, "_probe_proxy_network", fake_net)
    proxy = "http://user-region-US:pass@host:1000"
    first = probe_proxy(proxy, "US", "checkout", state=state)
    second = probe_proxy(proxy, "US", "checkout", state=state)

    assert first.ok and second.ok
    assert first.country_code == "US"
    # Second probe of the same proxy key is served from the cache, not the net.
    assert len(calls) == 1


def test_no_state_probe_is_never_cached(tmp_path, monkeypatch):
    calls = []

    def fake_net(value, expected, stage, timeout):
        calls.append(value)
        return ProxyProbeResult(
            ok=True, stage=stage, expected_country=expected, ip="1", country_code="US", country="US"
        )

    monkeypatch.setattr(paypal_proxy, "_probe_proxy_network", fake_net)
    proxy = "http://user-region-US:pass@host:1000"
    probe_proxy(proxy, "US", "checkout")
    probe_proxy(proxy, "US", "checkout")
    assert len(calls) == 2  # without state, every probe hits the network


def test_select_pool_skips_cooldown_and_prefers_healthy(tmp_path, monkeypatch):
    state = PayPalProxyState(
        tmp_path / "state.json",
        fail_skip_after=1,
        fail_cooldown_seconds=600,
        probe_cache_ttl_seconds=0,
    )
    bad = "http://user-region-US-sid-aaaa-t-5:pass@bad-exit:1000"
    good = "http://user-region-US-sid-bbbb-t-5:pass@good-exit:1000"
    # Push the first pool entry into its failure cooldown.
    state.record_result("checkout", bad, False, "timeout", "US")

    probed: list[str] = []

    def fake_net(value, expected, stage, timeout):
        probed.append(value)
        return ProxyProbeResult(
            ok=True, stage=stage, expected_country=expected, ip="1", country_code="US", country="US"
        )

    monkeypatch.setattr(paypal_proxy, "_probe_proxy_network", fake_net)
    selected, attempts = select_proxy_from_pool([bad, good], "US", "checkout", state=state)

    assert "good-exit" in selected
    # The cooling-down bad proxy is ranked out and never probed.
    assert all("bad-exit" not in value for value in probed)


def test_all_cooling_down_pool_fails_fast_without_reprobing(tmp_path, monkeypatch):
    """2026-12-30 测活(5): an all-dead pool was re-probed in full on every account.

    ``rank()`` drops candidates inside their failure cooldown; when it returned
    empty, ``select_proxy_from_pool`` fell back to raw order and probed all ten
    again (ten identical HTTP 502 rows per account). It must fail fast instead.
    """
    state = PayPalProxyState(tmp_path / "state.json", fail_skip_after=1, fail_cooldown_seconds=1800)
    pool = ["http://user-region-IN:pass@host:1000", "http://user-region-IN:pass@host:1001"]
    for proxy in pool:
        state.record_result("account_recovery", proxy, False, reason="HTTP 502")

    calls = []

    def fake_net(value, expected, stage, timeout):
        calls.append(value)
        return ProxyProbeResult(ok=False, stage=stage, expected_country=expected, error="HTTP 502")

    monkeypatch.setattr(paypal_proxy, "_probe_proxy_network", fake_net)

    selected, attempts = select_proxy_from_pool(pool, "IN", "account_recovery", state=state)

    assert selected == ""
    assert attempts == []
    assert calls == []


def test_stale_stage_rows_and_probes_are_pruned_on_save(tmp_path, monkeypatch):
    """``paypal_proxy_state.json`` only ever grew: 101 probe rows on 2026-12-30."""
    from sms_tool.proxy.stage_health import StageProxyState, _STALE_ROW_TTL_SECONDS

    state = StageProxyState(tmp_path / "state.json")
    state.record_result("account_recovery", "http://a-region-IN:pass@host:1000", False, reason="HTTP 502")
    state.record_probe(
        "http://a-region-IN:pass@host:1000",
        ProxyProbeResult(ok=False, stage="account_recovery", expected_country="IN", error="HTTP 502"),
    )
    stale_at = int(time.time()) - _STALE_ROW_TTL_SECONDS - 60
    data = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    for group in data["stages"].values():
        for row in group.values():
            row["last_fail"] = stale_at
    for row in data["probes"].values():
        row["checked_at"] = stale_at
    (tmp_path / "state.json").write_text(json.dumps(data), encoding="utf-8")

    fresh = StageProxyState(tmp_path / "state.json")
    fresh.record_result("account_recovery", "http://b-region-IN:pass@host:1001", True)

    after = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert len(after["probes"]) == 0
    rows = after["stages"]["account_recovery"]
    assert len(rows) == 1
    assert rows[next(iter(rows))]["success"] == 1
