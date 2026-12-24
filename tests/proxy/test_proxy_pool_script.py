"""Pytest contract tests for the Rust-only ``scripts/start_proxy_pool.py`` helpers.

The Python asyncio ``Socks5Server`` / ``proxy/pool.py`` implementation and its
1308-line unit test module were removed; these tests pin the surviving script
configuration, payload assembly and native binary launcher contract.
"""

from __future__ import annotations

import json
import socket
import subprocess
import time
import urllib.request
from argparse import Namespace
from pathlib import Path

import pytest

from scripts.start_proxy_pool import (
    _Upstream,
    _build_rust_config_payload,
    _can_use_rust_engine,
    _find_rust_proxy_pool_binary,
    _load_upstreams_from_str,
    _parse_args,
    _upstreams_from_proxy_cfg,
)


def test_upstreams_from_proxy_cfg_reads_pool_entries():
    cfg = {
        "proxy": {
            "pool": [
                {"url": "socks5://127.0.0.1:7897", "label": "clash"},
                {"url": "socks5://10.0.0.1:1080", "label": "remote", "username": "u", "password": "p"},
                "socks5://plain:1080",
            ]
        }
    }
    upstreams = _upstreams_from_proxy_cfg(cfg)
    assert len(upstreams) == 3
    assert upstreams[0].host == "127.0.0.1"
    assert upstreams[0].label == "clash"
    assert upstreams[1].username == "u"
    assert upstreams[1].password == "p"
    assert upstreams[2].host == "plain"


def test_upstreams_from_proxy_cfg_skips_unsupported_scheme_and_empty():
    cfg = {
        "proxy": {
            "pool": [
                "http://1.2.3.4:8080",
                "socks5://5.6.7.8:1080",
                "ftp://9.9.9.9:21",
                {"label": "no-url"},
                {"bogus": True},
            ]
        }
    }
    upstreams = _upstreams_from_proxy_cfg(cfg)
    assert [u.addr for u in upstreams] == ["1.2.3.4:8080", "5.6.7.8:1080"]
    assert [u.scheme for u in upstreams] == ["http", "socks5"]


def test_upstreams_priority_and_credentials_from_cfg():
    cfg = {
        "proxy": {
            "pool": [
                {"url": "socks5://127.0.0.1:17912", "label": "jp", "priority": 0},
                {"url": "socks5://127.0.0.1:7897", "label": "clash", "priority": 1},
            ]
        }
    }
    upstreams = _upstreams_from_proxy_cfg(cfg)
    assert upstreams[0].priority == 0
    assert upstreams[1].priority == 1


def test_load_upstreams_from_str_and_bad_url_raises():
    upstreams = _load_upstreams_from_str("socks5://a:1,socks5://b:2")
    assert [u.host for u in upstreams] == ["a", "b"]
    with pytest.raises(ValueError):
        _Upstream.from_url("http://")


def test_engine_argparse_rejects_python_engine():
    assert _parse_args(["--engine", "rust"]).engine == "rust"
    assert _parse_args([]).engine == "auto"
    with pytest.raises(SystemExit):
        _parse_args(["--engine", "python"])


def test_engine_selection_and_payload_redaction():
    u = _Upstream.from_url("http://alice:topsecret@127.0.0.1:8080")
    ok, reason = _can_use_rust_engine(Namespace(health_edge_probe=True), [u], binary=Path(__file__))
    assert ok and reason == ""

    https_u = _Upstream.from_url("https://127.0.0.1:8443")
    ok2, reason2 = _can_use_rust_engine(Namespace(health_edge_probe=False), [https_u], binary=Path(__file__))
    assert ok2 and reason2 == ""

    ok3, reason3 = _can_use_rust_engine(Namespace(health_edge_probe=False), [u], binary=Path("missing-binary-for-test"))
    assert not ok3 and "not built" in reason3

    payload = _build_rust_config_payload(
        host="127.0.0.1",
        port=18080,
        stats_host="127.0.0.1",
        stats_port=18081,
        health_interval=30.0,
        health_timeout=5.0,
        connect_timeout=10.0,
        sticky_ttl=900.0,
        upstreams=[u, https_u],
        hop_proxy=_Upstream.from_url("socks5://hopu:hopsecret@127.0.0.1:7890"),
        blocked_hosts=("dl.google.com", "gvt1.com"),
        health_edge_probe=True,
    )
    assert payload["sticky_session_ttl"] == 900.0
    assert payload["health_edge_probe"] is True
    assert payload["health_edge_target_host"] == "chatgpt.com"
    assert payload["health_edge_target_path"] == "/login"
    assert [item["scheme"] for item in payload["upstreams"]] == ["http", "https"]
    assert "topsecret" not in payload["upstreams"][0]["label"]
    assert payload["blocked_hosts"] == ["dl.google.com", "gvt1.com"]
    assert "hopsecret" not in payload["hop_proxy"]["label"]


@pytest.mark.skipif(_find_rust_proxy_pool_binary() is None, reason="proxy-pool-rs release binary not built")
def test_live_rust_binary_serves_stats_when_launched():
    def _free_port() -> int:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    binary = _find_rust_proxy_pool_binary()
    assert binary is not None
    socks_port, stats_port = _free_port(), _free_port()
    payload = _build_rust_config_payload(
        host="127.0.0.1",
        port=socks_port,
        stats_host="127.0.0.1",
        stats_port=stats_port,
        health_interval=0.0,
        health_timeout=2.0,
        connect_timeout=2.0,
        sticky_ttl=60.0,
        upstreams=[_Upstream.from_url("http://alice:pw123@127.0.0.1:9")],
    )
    proc = subprocess.Popen(
        [str(binary), "--config-stdin"],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert proc.stdin is not None
    try:
        proc.stdin.write(json.dumps(payload).encode("utf-8"))
        proc.stdin.close()
        stats = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{stats_port}/stats", timeout=1) as resp:
                    stats = json.loads(resp.read().decode("utf-8"))
                    break
            except OSError:
                time.sleep(0.05)
        assert stats is not None, "Rust proxy pool /stats did not come up in time"
        assert stats["status"] == "running"
        assert stats["engine"] == "rust-tokio"
        assert len(stats["upstreams"]) == 1
        assert "pw123" not in stats["upstreams"][0]["label"]
    finally:
        proc.terminate()
        proc.wait(timeout=5)
