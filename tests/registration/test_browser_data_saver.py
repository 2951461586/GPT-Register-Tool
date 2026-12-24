"""Tests for browser data saver and proxy bridge host blocking / traffic accounting (P1-1)."""

from __future__ import annotations

import http.server
import select
import socket
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from sms_tool.proxy.bridge import (
    LocalProxyBridge,
    _find_rust_bridge_binary,
    _host_matches_blocked,
    open_browser_proxy_bridge,
)
from sms_tool.proxy.entry import parse_proxy
from sms_tool.registration_drivers.data_saver import (
    BrowserDataSaverConfig,
    StaticAssetCache,
    install_playwright_data_saver,
    is_cacheable_static_asset,
    is_protected_url,
    should_abort_request,
)


def _socks5_exchange(port: int, host: str, target_port: int, payload: bytes = b"") -> tuple[int, bytes]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"\x05\x01\x00")
        assert sock.recv(2) == b"\x05\x00"
        hb = host.encode("ascii")
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + target_port.to_bytes(2, "big"))
        hdr = sock.recv(4)
        assert len(hdr) == 4 and hdr[3] == 1
        rep = hdr[1]
        assert len(sock.recv(6)) == 6
        if rep != 0:
            return rep, b""
        if payload:
            sock.sendall(payload)
        chunks = []
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        return rep, b"".join(chunks)


def test_host_matches_blocked_uses_domain_boundaries():
    rules = ("dl.google.com", "gvt1.com")
    assert _host_matches_blocked("dl.google.com", rules) is True
    assert _host_matches_blocked("DL.GOOGLE.COM.", rules) is True
    assert _host_matches_blocked("rr8---sn.gvt1.com", rules) is True
    assert _host_matches_blocked("notgvt1.com", rules) is False
    assert _host_matches_blocked("gvt1.com.evil.example", rules) is False
    assert _host_matches_blocked("chatgpt.com", rules) is False


@pytest.mark.skipif(_find_rust_bridge_binary() is None, reason="proxy-pool-rs binary not built")
def test_proxy_bridge_blocks_host_before_upstream_and_counts_it():
    upstream = parse_proxy("http://user:pass@127.0.0.1:9")
    assert upstream is not None
    bridge = LocalProxyBridge(upstream=upstream, blocked_hosts=("dl.google.com", "gvt1.com"))
    bridge.start()
    try:
        code, _ = _socks5_exchange(int(bridge.local_url.rsplit(":", 1)[1]), "rr1.gvt1.com", 443)
        snap = bridge.traffic_snapshot()
    finally:
        bridge.stop()
    assert code == 0x02
    assert snap["blocked_connections"] == 1
    assert snap["connections"] == 0


@pytest.mark.skipif(_find_rust_bridge_binary() is None, reason="proxy-pool-rs binary not built")
def test_proxy_bridge_tracks_traffic_through_local_upstream():
    class _PongHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "4")
            self.end_headers()
            self.wfile.write(b"pong")

        def log_message(self, *_args):
            return

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PongHandler)
    http_port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    def _relay_one_client(client_sock: socket.socket) -> None:
        up_sock = None
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = client_sock.recv(1024)
                if not chunk:
                    return
                buf += chunk
            target_host, target_port = buf.split(b"\r\n", 1)[0].decode().split()[1].rsplit(":", 1)
            up_sock = socket.create_connection((target_host, int(target_port)), timeout=5)
            client_sock.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            sockets = [client_sock, up_sock]
            while True:
                ready, _, _ = select.select(sockets, [], [], 2.0)
                if not ready:
                    return
                for src in ready:
                    dst = up_sock if src is client_sock else client_sock
                    data = src.recv(4096)
                    if not data:
                        return
                    dst.sendall(data)
        except OSError:
            pass
        finally:
            client_sock.close()
            if up_sock is not None:
                up_sock.close()

    lsock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    lsock.bind(("127.0.0.1", 0))
    lsock.listen(5)
    lsock.settimeout(0.5)
    proxy_port = lsock.getsockname()[1]
    stop_flag = threading.Event()

    def _accept_loop():
        while not stop_flag.is_set():
            try:
                conn, _ = lsock.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            threading.Thread(target=_relay_one_client, args=(conn,), daemon=True).start()

    threading.Thread(target=_accept_loop, daemon=True).start()
    upstream_proxy = parse_proxy(f"http://127.0.0.1:{proxy_port}")
    assert upstream_proxy is not None
    bridge = LocalProxyBridge(upstream=upstream_proxy, connect_timeout=3.0)
    bridge.start()
    try:
        code, body = _socks5_exchange(
            int(bridge.local_url.rsplit(":", 1)[1]), "127.0.0.1", http_port, b"GET / HTTP/1.0\r\n\r\n"
        )
        snap = bridge.traffic_snapshot()
    finally:
        bridge.stop()
        stop_flag.set()
        lsock.close()
        httpd.shutdown()
        httpd.server_close()
    assert code == 0
    assert b"pong" in body
    assert snap["connections"] == 1
    assert snap["upload_bytes"] > 0
    assert snap["download_bytes"] > 0


def test_open_browser_proxy_bridge_force_bridge_wraps_plain_socks():
    url, closer, bridge = open_browser_proxy_bridge(
        "socks5://127.0.0.1:9999",
        blocked_hosts=("dl.google.com",),
        connect_retries=2,
        force_bridge=True,
    )
    try:
        assert bridge is not None
        assert url.startswith("socks5h://127.0.0.1:")
        assert bridge.blocked_hosts == ("dl.google.com",)
        assert bridge.connect_retries == 2
    finally:
        closer()


def test_data_saver_rules_protect_auth_sentinel_and_captcha():
    cfg = BrowserDataSaverConfig(enabled=True)
    assert is_protected_url("https://sentinel.openai.com/sentinel/sdk.js") is True
    assert is_protected_url("https://chatgpt.com/cdn-cgi/challenge-platform/h/b") is True
    assert should_abort_request("https://chatgpt.com/cdn-cgi/challenge-platform/img.png", "image", cfg) == (False, "")
    assert should_abort_request("https://auth.openai.com/awe/api/v2/rum?x=1", "fetch", cfg)[0] is True
    assert should_abort_request("https://cdn.oaistatic.com/banner.webp", "image", cfg) == (True, "type:image")
    assert should_abort_request("https://cdn.oaistatic.com/assets/app-123.js", "script", cfg) == (False, "")

    assert is_cacheable_static_asset("https://cdn.oaistatic.com/assets/chunk-1.js", "script") is True
    assert is_cacheable_static_asset("https://chatgpt.com/_next/static/chunks/main.js", "script") is True
    assert is_cacheable_static_asset("https://chatgpt.com/backend-api/sentinel/req", "fetch") is False
    assert is_cacheable_static_asset("https://auth.openai.com/api/accounts/user/register", "script") is False
    assert is_cacheable_static_asset("https://cdn.oaistatic.com/assets/chunk-1.js", "script", method="POST") is False
    assert is_cacheable_static_asset("https://evil.example/assets/chunk-1.js", "script") is False


def test_static_asset_cache_round_trip_and_playwright_route(tmp_path: Path):
    cache_dir = tmp_path / "cache"
    cfg = BrowserDataSaverConfig(
        enabled=True,
        asset_cache_enabled=True,
        asset_cache_dir=str(cache_dir),
    )

    registered_handler = {}

    class _FakeContext:
        def route(self, pattern, handler):
            registered_handler["pattern"] = pattern
            registered_handler["handler"] = handler

    handle = install_playwright_data_saver(_FakeContext(), cfg)
    assert handle is not None
    assert registered_handler["pattern"] == "**/*"
    handler = registered_handler["handler"]

    # 1. Blocked image -> abort
    aborted = []
    route_img = SimpleNamespace(
        request=SimpleNamespace(url="https://cdn.oaistatic.com/pic.png", resource_type="image", method="GET"),
        abort=lambda: aborted.append("img"),
        continue_=lambda: pytest.fail("should abort image"),
    )
    handler(route_img)
    assert aborted == ["img"]

    # 2. Static JS miss -> fetch + cache + fulfill
    asset_url = "https://cdn.oaistatic.com/assets/app-abc.js"
    fulfilled: list[dict] = []
    fetched_resp = SimpleNamespace(
        status=200,
        headers={"content-type": "application/javascript", "set-cookie": "secret=1"},
        body=lambda: b"console.log('ok');",
    )
    route_miss = SimpleNamespace(
        request=SimpleNamespace(url=asset_url, resource_type="script", method="GET"),
        abort=lambda: pytest.fail("must not abort core script"),
        continue_=lambda: pytest.fail("should fetch for cache"),
        fetch=lambda: fetched_resp,
        fulfill=lambda **kw: fulfilled.append(kw),
    )
    handler(route_miss)
    assert len(fulfilled) == 1 and fulfilled[0]["response"] is fetched_resp

    # 3. Same static JS on a second request -> served from disk cache (no fetch!)
    fulfilled_hit: list[dict] = []
    route_hit = SimpleNamespace(
        request=SimpleNamespace(url=asset_url, resource_type="script", method="GET"),
        abort=lambda: pytest.fail("must not abort"),
        continue_=lambda: pytest.fail("should fulfill from cache"),
        fetch=lambda: pytest.fail("cache hit must not hit network"),
        fulfill=lambda **kw: fulfilled_hit.append(kw),
    )
    handler(route_hit)
    assert len(fulfilled_hit) == 1
    assert fulfilled_hit[0]["body"] == b"console.log('ok');"
    assert "set-cookie" not in fulfilled_hit[0]["headers"]
    assert fulfilled_hit[0]["headers"]["content-type"] == "application/javascript"

    snap = handle.snapshot()
    assert snap["aborted_requests"] == 1
    assert snap["cache_hits"] == 1
    assert snap["cache_recorded"] == 1
    assert snap["bytes_saved"] == len(b"console.log('ok');")
    assert "[DataSaver]" in handle.summary_line()


def test_data_saver_config_from_config_defaults_off_and_respects_env(monkeypatch):
    monkeypatch.delenv("BROWSER_DATA_SAVER", raising=False)
    assert BrowserDataSaverConfig.from_config({}).enabled is False
    assert (
        BrowserDataSaverConfig.from_config({"registration": {"browser_data_saver": {"enabled": True}}}).enabled is True
    )

    monkeypatch.setenv("BROWSER_DATA_SAVER", "1")
    assert BrowserDataSaverConfig.from_config({}).enabled is True

    cache = StaticAssetCache(Path("."), max_age_seconds=0)
    assert cache.put("https://chatgpt.com/api/auth/session", status=200, headers={}, body=b"{}") is False
