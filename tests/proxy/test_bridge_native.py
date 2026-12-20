"""D6 follow-up: native bridge plumbing lives in `bridge_native`; https is native-capable."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

from sms_tool.proxy import bridge, bridge_native
from sms_tool.proxy.entry import parse_proxy


def _entry(url: str):
    parsed = parse_proxy(url)
    assert parsed is not None
    return parsed


def test_build_native_payload_carries_upstreams_hop_and_options():
    payload = bridge_native.build_native_payload(
        listen_host="127.0.0.1",
        listen_port=18080,
        connect_timeout=9.5,
        connect_retries=2,
        upstreams=[_entry("http://u:p@127.0.0.1:8080"), _entry("https://u:p@127.0.0.1:8443")],
        hop_proxy=_entry("socks5://127.0.0.1:7890"),
        blocked_hosts=("dl.google.com",),
        sticky_session_ttl=3600.0,
    )
    assert payload["listen_port"] == 18080
    assert payload["connect_timeout"] == 9.5
    assert payload["connect_retries"] == 2
    assert payload["blocked_hosts"] == ["dl.google.com"]
    assert payload["sticky_session_ttl"] == 3600.0
    assert [row["scheme"] for row in payload["upstreams"]] == ["http", "https"]
    assert payload["hop_proxy"]["scheme"] == "socks5"
    assert payload["enable_stats"] is True
    assert payload["print_ready"] is True


def test_build_native_payload_without_hop_or_sticky_ttl_keeps_old_shape():
    payload = bridge_native.build_native_payload(
        listen_host="127.0.0.1",
        listen_port=0,
        connect_timeout=10.0,
        connect_retries=0,
        upstreams=[_entry("http://127.0.0.1:8080")],
    )
    assert "hop_proxy" not in payload
    assert "sticky_session_ttl" not in payload
    assert payload["blocked_hosts"] == []


def test_traffic_snapshot_aggregates_and_sorts_destinations():
    stats = {
        "a.example:443": bridge_native._DestinationStats(upload_bytes=10, download_bytes=20, connections=2),
        "b.example:443": bridge_native._DestinationStats(
            upload_bytes=100,
            download_bytes=1,
            connections=1,
            blocked_connections=1,
            retries=3,
            recovered_connections=1,
            failed_connections=1,
        ),
    }
    snap = bridge_native.traffic_snapshot_from_stats(stats)
    assert snap["upload_bytes"] == 110
    assert snap["download_bytes"] == 21
    assert snap["total_bytes"] == 131
    assert snap["connections"] == 3
    assert snap["failed_connections"] == 1
    assert snap["blocked_connections"] == 1
    assert snap["connect_retry_count"] == 3
    assert snap["recovered_connection_count"] == 1
    assert [row["target"] for row in snap["destinations"]] == ["b.example:443", "a.example:443"]


def test_bridge_reexports_native_helpers_for_historical_patches():
    for name in (
        "_find_rust_bridge_binary",
        "_spawn_native_bridge",
        "_upstream_spec_dict",
        "_resolve_hop_proxy",
        "_normalize_blocked_hosts",
        "_host_matches_blocked",
        "_addr_type",
        "_format_host_port",
        "build_native_payload",
        "fetch_native_traffic",
        "traffic_snapshot_from_stats",
    ):
        assert getattr(bridge, name) is getattr(bridge_native, name)


def test_protocol_pool_bridge_start_payload_accepts_https_upstreams_and_hop():
    captured: list[dict] = []

    class _Proc:
        def poll(self):
            return None

        def terminate(self):
            return None

        def wait(self, timeout=None):
            return 0

        def kill(self):
            return None

    class _Pool(bridge.ProtocolProxyPoolBridge):
        pass

    pool = _Pool(
        proxies=("http://u:p@127.0.0.1:8080", "https://u:p@127.0.0.1:8443"),
        hop_proxy="https://hu:hp@127.0.0.1:9443",
        engine="rust",
    )
    assert len(pool._entries) == 2

    def fake_spawn(binary, payload, *, label):
        captured.append(payload)
        return _Proc(), 19000, 19001

    with (
        patch.object(bridge, "_find_rust_bridge_binary", return_value=Path(__file__)),
        patch.object(bridge, "_spawn_native_bridge", side_effect=fake_spawn),
    ):
        assert pool.start() == 19000

    assert [row["scheme"] for row in captured[0]["upstreams"]] == ["http", "https"]
    assert captured[0]["hop_proxy"]["scheme"] == "https"
    assert captured[0]["sticky_session_ttl"] >= 60.0
    # ``endpoint_for`` must now route an https upstream through its pin slot too.
    pinned = pool.endpoint_for("https://u:p@127.0.0.1:8443")
    assert pinned.startswith("socks5h://pin-1")
    pool.stop()


def test_local_bridge_traffic_snapshot_uses_native_helper():
    lb = bridge.LocalProxyBridge(upstream=_entry("http://127.0.0.1:8080"), engine="python")
    lb._dest_entry("x.example:443").upload_bytes = 5
    snap = lb.traffic_snapshot()
    assert snap["upload_bytes"] == 5
    assert snap["destinations"][0]["target"] == "x.example:443"
