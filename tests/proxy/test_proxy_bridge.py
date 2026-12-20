"""Unit tests for sms_tool.proxy.bridge (local SOCKS5 bridge lifecycle)."""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import socket
import struct
import time
import unittest
from unittest.mock import patch

from sms_tool.proxy.bridge import (
    LocalProxyBridge,
    async_proxy_for_browser,
    needs_bridge,
    open_browser_proxy_bridge,
    proxy_for_browser,
)
from sms_tool.proxy.entry import ProxyEntry, parse_proxy


class TestLocalProxyBridgeLifecycle(unittest.TestCase):
    def setUp(self):
        upstream = parse_proxy("socks5://user:pass@127.0.0.1:9999")
        assert upstream is not None, "the fixture proxy must parse"
        self.upstream = upstream

    def test_start_binds_port_and_local_url(self):
        bridge = LocalProxyBridge(upstream=self.upstream)
        try:
            port = bridge.start()
            self.assertGreater(port, 0)
            self.assertEqual(bridge.local_url, f"socks5h://127.0.0.1:{port}")
        finally:
            bridge.stop()

    def test_context_manager_starts_and_stops(self):
        with LocalProxyBridge(upstream=self.upstream) as bridge:
            self.assertGreater(bridge.start(), 0)  # idempotent: already started
        # after exit, no port
        self.assertEqual(bridge._port, 0)

    def test_local_url_requires_start(self):
        bridge = LocalProxyBridge(upstream=self.upstream)
        with self.assertRaises(RuntimeError):
            _ = bridge.local_url

    def test_no_upstream_raises_on_start(self):
        bridge = LocalProxyBridge(upstream=None)
        with self.assertRaises(RuntimeError):
            bridge.start()

    @patch("sms_tool.proxy.bridge.LocalProxyBridge._connect_upstream")
    def test_start_stop_does_not_connect_upstream(self, mock_connect):
        bridge = LocalProxyBridge(upstream=self.upstream)
        try:
            bridge.start()
            mock_connect.assert_not_called()
        finally:
            bridge.stop()


class TestNeedsBridge(unittest.TestCase):
    def test_no_proxy(self):
        self.assertFalse(needs_bridge(""))
        self.assertFalse(needs_bridge(None))

    def test_credentials_need_bridge(self):
        self.assertTrue(needs_bridge("socks5://user:pass@host:1080"))
        self.assertTrue(needs_bridge("host:1080:user:pass"))

    def test_http_needs_bridge(self):
        self.assertTrue(needs_bridge("http://host:8080"))

    def test_plain_socks_does_not(self):
        self.assertFalse(needs_bridge("socks5://host:1080"))
        self.assertFalse(needs_bridge("socks5h://host:1080"))


class TestProxyForBrowser(unittest.TestCase):
    def test_empty_returns_noop(self):
        url, closer = proxy_for_browser("")
        self.assertEqual(url, "")
        closer()  # no-op

    def test_plain_socks_passthrough(self):
        url, closer = proxy_for_browser("socks5://host:1080")
        self.assertEqual(url, "socks5://host:1080")
        closer()

    def test_credential_socks_bridges_to_local(self):
        url, closer = proxy_for_browser("socks5://user:pass@host:1080")
        try:
            self.assertTrue(url.startswith("socks5h://127.0.0.1:"))
            port = int(url.rsplit(":", 1)[1])
            self.assertGreater(port, 0)
        finally:
            closer()

    def test_http_bridges_to_local(self):
        url, closer = proxy_for_browser("http://user:pass@host:8080")
        try:
            self.assertTrue(url.startswith("socks5h://127.0.0.1:"))
        finally:
            closer()


# Long enough to blow any sane assertion budget, short enough that a regression
# fails in seconds instead of hanging the suite.
_HANG_SECONDS = 5.0


class _FakeWriter:
    """Minimal asyncio.StreamWriter stand-in."""

    def __init__(self):
        self.written = b""
        self.closed = False
        self.wait_closed_called = False

    def write(self, data: bytes) -> None:
        self.written += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        self.wait_closed_called = True


class _ScriptedReader:
    """StreamReader stand-in returning canned lines, then EOF."""

    def __init__(self, *lines: bytes):
        self._lines = list(lines)

    async def readline(self) -> bytes:
        return self._lines.pop(0) if self._lines else b""


class _HangingReader:
    """Accepts the socket but never answers the CONNECT — the P1-4 hang.

    Deliberately finite (not ``sleep(3600)``): if the timeout is ever removed
    again this has to surface as a slow, failing test, not a hung suite.
    """

    async def readline(self) -> bytes:
        await asyncio.sleep(_HANG_SECONDS)
        return b""


class TestHttpUpstreamConnectTimeout(unittest.TestCase):
    """P1-4: the HTTP CONNECT branch must be bounded like the SOCKS branch."""

    def setUp(self):
        upstream = parse_proxy("http://user:pass@upstream.example:8080")
        assert upstream is not None, "the fixture proxy must parse"
        self.upstream = upstream
        self.bridge = LocalProxyBridge(upstream=self.upstream, connect_timeout=0.05)

    def _run(self, coro):
        return asyncio.run(coro)

    def test_tcp_connect_is_bounded(self):
        async def _never_connects(*args, **kwargs):
            await asyncio.sleep(_HANG_SECONDS)
            return _ScriptedReader(), _FakeWriter()

        async def _scenario():
            with patch("asyncio.open_connection", new=_never_connects):
                started = time.monotonic()
                with self.assertRaises(ConnectionError) as ctx:
                    await self.bridge._connect_http_upstream(self.upstream, "chat.example", 443)
                return str(ctx.exception), time.monotonic() - started

        message, elapsed = self._run(_scenario())
        self.assertIn("connect failed", message)
        self.assertLess(elapsed, 2.0, f"connect was not bounded: {elapsed:.1f}s")

    def test_unanswered_connect_response_is_bounded_and_closes_the_socket(self):
        writer = _FakeWriter()

        async def _accepts_but_stays_silent(*args, **kwargs):
            return _HangingReader(), writer

        async def _scenario():
            with patch("asyncio.open_connection", new=_accepts_but_stays_silent):
                started = time.monotonic()
                with self.assertRaises(ConnectionError):
                    await self.bridge._connect_http_upstream(self.upstream, "chat.example", 443)
                return time.monotonic() - started

        elapsed = self._run(_scenario())
        self.assertLess(elapsed, 2.0, f"CONNECT response was not bounded: {elapsed:.1f}s")
        self.assertTrue(writer.closed, "a timed-out CONNECT must not leak the socket")

    def test_successful_connect_returns_the_streams(self):
        reader = _ScriptedReader(b"HTTP/1.1 200 Connection established\r\n", b"\r\n")
        writer = _FakeWriter()

        async def _ok(*args, **kwargs):
            return reader, writer

        async def _scenario():
            with patch("asyncio.open_connection", new=_ok):
                return await self.bridge._connect_http_upstream(self.upstream, "chat.example", 443)

        got_r, got_w = self._run(_scenario())
        self.assertIs(got_r, reader)
        self.assertIs(got_w, writer)
        self.assertFalse(writer.closed)
        self.assertIn(b"CONNECT chat.example:443 HTTP/1.1", writer.written)
        self.assertIn(b"Proxy-Authorization: Basic ", writer.written)

    def test_non_2xx_closes_the_socket(self):
        reader = _ScriptedReader(b"HTTP/1.1 403 Forbidden\r\n", b"\r\n")
        writer = _FakeWriter()

        async def _forbidden(*args, **kwargs):
            return reader, writer

        async def _scenario():
            with patch("asyncio.open_connection", new=_forbidden):
                with self.assertRaises(ConnectionError) as ctx:
                    await self.bridge._connect_http_upstream(self.upstream, "chat.example", 443)
            return str(ctx.exception)

        message = self._run(_scenario())
        self.assertIn("403", message)
        self.assertTrue(writer.closed)


class TestAsyncProxyForBrowser(unittest.TestCase):
    def test_plain_socks_passthrough_async(self):
        async def _run():
            url, closer = await async_proxy_for_browser("socks5h://host:1080")
            await closer()
            return url

        url = asyncio.run(_run())
        self.assertEqual(url, "socks5h://host:1080")

    def test_credential_socks_bridges_async(self):
        async def _run():
            url, closer = await async_proxy_for_browser("socks5://user:pass@host:1080")
            try:
                return url
            finally:
                await closer()

        url = asyncio.run(_run())
        self.assertTrue(url.startswith("socks5h://127.0.0.1:"))


async def _pipe_pair(
    r1: asyncio.StreamReader, w1: asyncio.StreamWriter, r2: asyncio.StreamReader, w2: asyncio.StreamWriter
) -> None:
    async def _copy(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
        try:
            while True:
                chunk = await src.read(4096)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except (asyncio.CancelledError, ConnectionError, OSError):
            pass
        finally:
            try:
                if dst.can_write_eof():
                    dst.write_eof()
            except OSError:
                pass

    await asyncio.gather(_copy(r1, w2), _copy(r2, w1), return_exceptions=True)


async def _start_echo_server() -> tuple[asyncio.Server, int]:
    async def _handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            data = await r.read(1024)
            if data:
                w.write(b"ECHO:" + data)
                await w.drain()
        finally:
            w.close()
            await w.wait_closed()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    return server, int(server.sockets[0].getsockname()[1])


async def _start_mock_socks5_proxy(
    *,
    expected_auth: tuple[str, str] | None = None,
    reject_connect: bool = False,
) -> tuple[asyncio.Server, int, list[tuple[str, int]]]:
    seen: list[tuple[str, int]] = []

    async def _handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            hdr = await r.readexactly(2)
            methods = await r.readexactly(hdr[1])
            if expected_auth is not None:
                if 0x02 not in methods:
                    w.write(b"\x05\xff")
                    await w.drain()
                    return
                w.write(b"\x05\x02")
                await w.drain()
                ver_u = await r.readexactly(2)
                user = (await r.readexactly(ver_u[1])).decode("utf-8")
                plen = (await r.readexactly(1))[0]
                pwd = (await r.readexactly(plen)).decode("utf-8")
                if (user, pwd) != expected_auth:
                    w.write(b"\x01\x01")
                    await w.drain()
                    return
                w.write(b"\x01\x00")
                await w.drain()
            else:
                w.write(b"\x05\x00")
                await w.drain()

            req = await r.readexactly(4)
            atyp = req[3]
            if atyp == 1:
                host = socket.inet_ntoa(await r.readexactly(4))
            elif atyp == 3:
                ln = (await r.readexactly(1))[0]
                host = (await r.readexactly(ln)).decode("ascii")
            else:
                host = socket.inet_ntop(socket.AF_INET6, await r.readexactly(16))
            port = struct.unpack("!H", await r.readexactly(2))[0]
            seen.append((host, port))
            if reject_connect:
                w.write(b"\x05\x05\x00\x01\x00\x00\x00\x00\x00\x00")
                await w.drain()
                return
            up_r, up_w = await asyncio.open_connection(host, port)
            w.write(b"\x05\x00\x00\x01\x7f\x00\x00\x01\x00\x00")
            await w.drain()
            try:
                await _pipe_pair(r, w, up_r, up_w)
            finally:
                up_w.close()
                await up_w.wait_closed()
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            w.close()
            await w.wait_closed()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    return server, int(server.sockets[0].getsockname()[1]), seen


async def _start_mock_http_proxy(
    *,
    expected_auth: tuple[str, str] | None = None,
) -> tuple[asyncio.Server, int, list[tuple[str, int]]]:
    seen: list[tuple[str, int]] = []
    expected_token = (
        base64.b64encode(f"{expected_auth[0]}:{expected_auth[1]}".encode("utf-8")).decode("ascii")
        if expected_auth
        else ""
    )

    async def _handle(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        try:
            first = (await r.readline()).decode("ascii", errors="replace").strip()
            parts = first.split()
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                w.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
                await w.drain()
                return
            host, port_text = parts[1].rsplit(":", 1)
            port = int(port_text)
            auth_header = ""
            while True:
                line = await r.readline()
                if line in (b"\r\n", b"\n", b""):
                    break
                text = line.decode("ascii", errors="replace")
                if text.lower().startswith("proxy-authorization:"):
                    auth_header = text.split(":", 1)[1].strip()
            if expected_token and auth_header != f"Basic {expected_token}":
                w.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                await w.drain()
                return
            seen.append((host, port))
            up_r, up_w = await asyncio.open_connection(host, port)
            w.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await w.drain()
            try:
                await _pipe_pair(r, w, up_r, up_w)
            finally:
                up_w.close()
                await up_w.wait_closed()
        except (ConnectionError, OSError, ValueError):
            pass
        finally:
            w.close()
            await w.wait_closed()

    server = await asyncio.start_server(_handle, "127.0.0.1", 0)
    return server, int(server.sockets[0].getsockname()[1]), seen


async def _socks5_client_exchange(
    bridge_port: int, target_host: str, target_port: int, payload: bytes
) -> tuple[int, bytes]:
    r, w = await asyncio.open_connection("127.0.0.1", bridge_port)
    try:
        w.write(b"\x05\x01\x00")
        await w.drain()
        assert await r.readexactly(2) == b"\x05\x00"
        host_bytes = target_host.encode("ascii")
        w.write(bytes([5, 1, 0, 3, len(host_bytes)]) + host_bytes + struct.pack("!H", target_port))
        await w.drain()
        rep = await r.readexactly(4)
        atyp = rep[3]
        if atyp == 1:
            await r.readexactly(4)
        elif atyp == 3:
            ln = (await r.readexactly(1))[0]
            await r.readexactly(ln)
        else:
            await r.readexactly(16)
        await r.readexactly(2)
        if rep[1] != 0:
            return rep[1], b""
        w.write(payload)
        await w.drain()
        if w.can_write_eof():
            w.write_eof()
        received = await r.read(4096)
        return rep[1], received
    finally:
        w.close()
        await w.wait_closed()


class TestTwoHopProxyChaining(unittest.TestCase):
    def _run_chain_case(self, hop_scheme: str, upstream_scheme: str) -> None:
        async def _scenario():
            echo_srv, echo_port = await _start_echo_server()
            if hop_scheme == "socks5":
                hop_srv, hop_port, hop_seen = await _start_mock_socks5_proxy(expected_auth=("hopu", "hopp"))
            else:
                hop_srv, hop_port, hop_seen = await _start_mock_http_proxy(expected_auth=("hopu", "hopp"))
            if upstream_scheme == "socks5":
                up_srv, up_port, up_seen = await _start_mock_socks5_proxy(expected_auth=("upu", "upp"))
            else:
                up_srv, up_port, up_seen = await _start_mock_http_proxy(expected_auth=("upu", "upp"))

            hop_entry = parse_proxy(f"{hop_scheme}://hopu:hopp@127.0.0.1:{hop_port}")
            up_entry = parse_proxy(f"{upstream_scheme}://upu:upp@127.0.0.1:{up_port}")
            try:
                async with LocalProxyBridge(upstream=up_entry, hop_proxy=hop_entry, connect_timeout=3.0) as bridge:
                    code, reply = await _socks5_client_exchange(bridge._port, "127.0.0.1", echo_port, b"ping-two-hop")
                    snap = bridge.traffic_snapshot()
                return code, reply, hop_seen, up_seen, up_port, echo_port, snap
            finally:
                for srv in (echo_srv, hop_srv, up_srv):
                    srv.close()
                    await srv.wait_closed()

        code, reply, hop_seen, up_seen, up_port, echo_port, snap = asyncio.run(_scenario())
        self.assertEqual(code, 0)
        self.assertEqual(reply, b"ECHO:ping-two-hop")
        self.assertEqual(hop_seen, [("127.0.0.1", up_port)])
        self.assertEqual(up_seen, [("127.0.0.1", echo_port)])
        self.assertGreater(snap["upload_bytes"], 0)
        self.assertGreater(snap["download_bytes"], 0)

    def test_socks5_to_socks5_two_hop_chain(self):
        self._run_chain_case("socks5", "socks5")

    def test_http_to_socks5_two_hop_chain(self):
        self._run_chain_case("http", "socks5")

    def test_socks5_to_http_two_hop_chain(self):
        self._run_chain_case("socks5", "http")

    def test_http_to_http_two_hop_chain(self):
        self._run_chain_case("http", "http")

    def test_blocked_host_short_circuits_before_dialing_hop_proxy(self):
        async def _scenario():
            hop_srv, hop_port, hop_seen = await _start_mock_socks5_proxy()
            up_entry = parse_proxy("socks5://127.0.0.1:9999")
            hop_entry = parse_proxy(f"socks5://127.0.0.1:{hop_port}")
            try:
                async with LocalProxyBridge(
                    upstream=up_entry,
                    hop_proxy=hop_entry,
                    blocked_hosts=("dl.google.com",),
                    connect_timeout=2.0,
                ) as bridge:
                    code, reply = await _socks5_client_exchange(bridge._port, "dl.google.com", 443, b"x")
                    snap = bridge.traffic_snapshot()
                return code, reply, hop_seen, snap
            finally:
                hop_srv.close()
                await hop_srv.wait_closed()

        code, reply, hop_seen, snap = asyncio.run(_scenario())
        self.assertEqual(code, 0x02)
        self.assertEqual(reply, b"")
        self.assertEqual(hop_seen, [])
        self.assertEqual(snap["blocked_connections"], 1)

    def test_two_hop_failure_and_logs_never_expose_plaintext_passwords(self):
        async def _scenario():
            hop_srv, hop_port, _ = await _start_mock_socks5_proxy()
            up_srv, up_port, _ = await _start_mock_socks5_proxy(
                expected_auth=("right_user", "right_pass"),
                reject_connect=True,
            )
            hop_entry = parse_proxy(f"socks5://hopuser:SECRET_HOP_PW@127.0.0.1:{hop_port}")
            up_entry = parse_proxy(f"socks5://upuser:SECRET_UP_PW@127.0.0.1:{up_port}")
            try:
                with self.assertLogs("proxy_bridge", level=logging.DEBUG) as logs:
                    async with LocalProxyBridge(upstream=up_entry, hop_proxy=hop_entry, connect_timeout=2.0) as bridge:
                        code, _ = await _socks5_client_exchange(bridge._port, "example.invalid", 443, b"hi")
                return code, "\n".join(logs.output)
            finally:
                for srv in (hop_srv, up_srv):
                    srv.close()
                    await srv.wait_closed()

        code, combined_logs = asyncio.run(_scenario())
        self.assertNotEqual(code, 0)
        self.assertNotIn("SECRET_HOP_PW", combined_logs)
        self.assertNotIn("SECRET_UP_PW", combined_logs)
        self.assertIn("hop ", combined_logs)

    def test_helpers_force_bridge_when_hop_proxy_explicit_or_env(self):
        self.assertTrue(needs_bridge("socks5://host:1080", hop_proxy="socks5://127.0.0.1:7890"))
        url, closer, bridge = open_browser_proxy_bridge(
            "socks5://host:1080",
            hop_proxy="http://127.0.0.1:7890",
        )
        try:
            self.assertTrue(url.startswith("socks5h://127.0.0.1:"))
            assert bridge is not None
            assert isinstance(bridge.hop_proxy, ProxyEntry)
            self.assertEqual(bridge.hop_proxy.port, 7890)
        finally:
            closer()

        with patch.dict(os.environ, {"GPT_PROXY_CHAIN_HOP": "socks5://127.0.0.1:10808"}, clear=False):
            self.assertTrue(needs_bridge("socks5://host:1080"))
            env_url, env_closer = proxy_for_browser("socks5://host:1080")
            try:
                self.assertTrue(env_url.startswith("socks5h://127.0.0.1:"))
            finally:
                env_closer()

            async def _check_async():
                a_url, a_closer = await async_proxy_for_browser("socks5://host:1080")
                try:
                    return a_url
                finally:
                    await a_closer()

            self.assertTrue(asyncio.run(_check_async()).startswith("socks5h://127.0.0.1:"))


class TestRustBridgeEngineParity(unittest.TestCase):
    def test_rust_and_python_engines_match_on_two_hop_blocking_and_post_stop_snapshot(self):
        from sms_tool.proxy.bridge import _find_rust_bridge_binary

        if _find_rust_bridge_binary() is None:
            self.skipTest("native/proxy_pool_rs binary not built in this environment")

        async def _run_engine(engine: str):
            echo_srv, echo_port = await _start_echo_server()
            hop_srv, hop_port, hop_seen = await _start_mock_http_proxy(expected_auth=("h1", "p1"))
            up_srv, up_port, up_seen = await _start_mock_socks5_proxy(expected_auth=("u2", "p2"))
            hop_entry = parse_proxy(f"http://h1:p1@127.0.0.1:{hop_port}")
            up_entry = parse_proxy(f"socks5://u2:p2@127.0.0.1:{up_port}")
            try:
                async with LocalProxyBridge(
                    upstream=up_entry,
                    hop_proxy=hop_entry,
                    blocked_hosts=("blocked.example",),
                    connect_timeout=3.0,
                    engine=engine,
                ) as bridge:
                    code_ok, reply = await _socks5_client_exchange(bridge._port, "127.0.0.1", echo_port, b"parity-msg")
                    code_blk, reply_blk = await _socks5_client_exchange(bridge._port, "sub.blocked.example", 443, b"x")
                    live_snap = bridge.traffic_snapshot()
                post_snap = bridge.traffic_snapshot()
                return code_ok, reply, code_blk, reply_blk, hop_seen, up_seen, live_snap, post_snap
            finally:
                for srv in (echo_srv, hop_srv, up_srv):
                    srv.close()
                    await srv.wait_closed()

        rust_res = asyncio.run(_run_engine("rust"))
        py_res = asyncio.run(_run_engine("python"))

        self.assertEqual(rust_res[0], 0)
        self.assertEqual(rust_res[1], b"ECHO:parity-msg")
        self.assertEqual(rust_res[2], 0x02)
        self.assertEqual(rust_res[3], b"")
        self.assertEqual(rust_res[:4], py_res[:4])
        self.assertEqual(len(rust_res[4]), 1)
        self.assertEqual(len(rust_res[5]), 1)
        for snap in (rust_res[6], rust_res[7]):
            self.assertEqual(snap["blocked_connections"], 1)
            self.assertEqual(snap["connections"], 1)
            self.assertEqual(snap["upload_bytes"], len(b"parity-msg"))
            self.assertEqual(snap["download_bytes"], len(b"ECHO:parity-msg"))

    def test_https_upstream_is_native_capable_and_python_still_opt_in(self):
        from pathlib import Path
        from unittest.mock import patch
        from sms_tool.proxy import bridge as bridge_module

        https_entry = parse_proxy("https://user:pass@127.0.0.1:8443")
        assert https_entry is not None
        fake_binary = Path(__file__)
        with patch.object(bridge_module, "_find_rust_bridge_binary", return_value=fake_binary):
            auto_bridge = LocalProxyBridge(upstream=https_entry, engine="auto")
            self.assertEqual(auto_bridge._select_native_binary(), fake_binary)
            forced_bridge = LocalProxyBridge(upstream=https_entry, engine="rust")
            self.assertEqual(forced_bridge._select_native_binary(), fake_binary)

        python_bridge = LocalProxyBridge(upstream=https_entry, engine="python")
        self.assertIsNone(python_bridge._select_native_binary())

        with patch.object(bridge_module, "_find_rust_bridge_binary", return_value=None):
            missing_bridge = LocalProxyBridge(upstream=https_entry, engine="rust")
            with self.assertRaises(RuntimeError):
                missing_bridge._select_native_binary()

    def test_protocol_proxy_pool_scope_pins_each_session_to_its_own_upstream_slot(self):
        import http.server
        import threading
        from sms_tool.proxy.bridge import _find_rust_bridge_binary, protocol_proxy_pool_scope
        from sms_tool.registration.protocol_helpers import (
            _new_registration_session,
            rebind_registration_session_proxy,
        )

        if _find_rust_bridge_binary() is None:
            self.skipTest("native/proxy_pool_rs binary not built in this environment")

        class _PingHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", "4")
                self.end_headers()
                self.wfile.write(b"pong")

            def log_message(self, *_args):
                return

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PingHandler)
        http_port = httpd.server_address[1]
        http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        http_thread.start()

        loop = asyncio.new_event_loop()
        bg_ready = threading.Event()
        holders: dict[str, object] = {}

        def _run_upstreams() -> None:
            asyncio.set_event_loop(loop)

            async def _setup():
                s1, p1, seen1 = await _start_mock_socks5_proxy(expected_auth=("slot0", "pw0"))
                s2, p2, seen2 = await _start_mock_socks5_proxy(expected_auth=("slot1", "pw1"))
                holders.update(s1=s1, p1=p1, seen1=seen1, s2=s2, p2=p2, seen2=seen2)
                bg_ready.set()

            loop.run_until_complete(_setup())
            loop.run_forever()

        up_thread = threading.Thread(target=_run_upstreams, daemon=True)
        up_thread.start()
        self.assertTrue(bg_ready.wait(timeout=5.0))

        try:
            proxy_a = f"socks5://slot0:pw0@127.0.0.1:{holders['p1']}"
            proxy_b = f"socks5://slot1:pw1@127.0.0.1:{holders['p2']}"
            cfg = {"registration": {"protocol_proxy_pool_bridge": True}}

            with protocol_proxy_pool_scope([proxy_a, proxy_b], engine="rust") as pool:
                self.assertIsNotNone(pool)
                assert pool is not None
                self.assertIn("pin-0:sticky@", pool.endpoint_for(proxy_a))
                self.assertIn("pin-1:sticky@", pool.endpoint_for(proxy_b))

                session = _new_registration_session(proxy_a, config=cfg)
                try:
                    self.assertEqual(session.proxies["http"], pool.endpoint_for(proxy_a))
                    resp_a = session.get(f"http://127.0.0.1:{http_port}/ping", timeout=5)
                    self.assertEqual(resp_a.status_code, 200)
                    self.assertEqual(resp_a.content, b"pong")

                    rebind_registration_session_proxy(session, proxy_b, config=cfg)
                    self.assertEqual(session.proxies["http"], pool.endpoint_for(proxy_b))
                    resp_b = session.get(f"http://127.0.0.1:{http_port}/ping", timeout=5)
                    self.assertEqual(resp_b.status_code, 200)
                    self.assertEqual(resp_b.content, b"pong")
                finally:
                    session.close()

            seen1 = holders["seen1"]
            seen2 = holders["seen2"]
            assert isinstance(seen1, list) and isinstance(seen2, list)
            self.assertEqual(len(seen1), 1)
            self.assertEqual(len(seen2), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()

            async def _shutdown():
                for key in ("s1", "s2"):
                    srv = holders.get(key)
                    if srv is not None:
                        srv.close()  # type: ignore[attr-defined]
                        await srv.wait_closed()  # type: ignore[attr-defined]

            fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
            fut.result(timeout=3.0)
            loop.call_soon_threadsafe(loop.stop)
            up_thread.join(timeout=3.0)

    def test_protocol_proxy_pool_scope_forwards_rotated_sticky_sid_without_spawning_fallback_bridge(self):
        import http.server
        import threading
        from sms_tool.proxy.bridge import (
            _find_rust_bridge_binary,
            protocol_proxy_pool_scope,
            resolve_protocol_proxy_bridge,
        )
        from sms_tool.proxy.entry import rotate_session
        from sms_tool.registration.protocol_helpers import _new_registration_session

        if _find_rust_bridge_binary() is None:
            self.skipTest("native/proxy_pool_rs binary not built in this environment")

        class _PingHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *_args):
                return

        httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PingHandler)
        http_port = httpd.server_address[1]
        http_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        http_thread.start()

        base_user = "acct-sessid-init0001-sessTime-15"
        rotated_proxy_holder: dict[str, str] = {}
        loop = asyncio.new_event_loop()
        bg_ready = threading.Event()
        holders: dict[str, object] = {}

        base_stub = f"socks5://{base_user}:pw0@127.0.0.1:1080"
        rotated_stub = rotate_session(base_stub)
        rotated_parsed = parse_proxy(rotated_stub)
        assert rotated_parsed is not None and rotated_parsed.username != base_user
        rotated_user = rotated_parsed.username

        def _run_upstream() -> None:
            asyncio.set_event_loop(loop)

            async def _setup():
                # Upstream accepts ONLY the rotated sticky username, proving dynamic credential forwarding.
                srv, port, seen = await _start_mock_socks5_proxy(expected_auth=(rotated_user, "pw0"))
                holders.update(srv=srv, port=port, seen=seen)
                bg_ready.set()

            loop.run_until_complete(_setup())
            loop.run_forever()

        up_thread = threading.Thread(target=_run_upstream, daemon=True)
        up_thread.start()
        self.assertTrue(bg_ready.wait(timeout=5.0))

        try:
            port = holders["port"]
            base_proxy = f"socks5://{base_user}:pw0@127.0.0.1:{port}"
            rotated_proxy = f"socks5://{rotated_user}:pw0@127.0.0.1:{port}"
            rotated_proxy_holder["url"] = rotated_proxy
            cfg = {"registration": {"protocol_proxy_pool_bridge": True}}

            with (
                protocol_proxy_pool_scope([base_proxy], engine="rust") as pool,
                patch("sms_tool.proxy.bridge.open_browser_proxy_bridge") as mock_fallback,
            ):
                self.assertIsNotNone(pool)
                assert pool is not None
                endpoint = pool.endpoint_for(rotated_proxy)
                self.assertTrue(endpoint.startswith("socks5h://pin-0."))
                self.assertIn(":sticky@127.0.0.1:", endpoint)

                resolved_url, closer, bridge_obj = resolve_protocol_proxy_bridge(rotated_proxy)
                self.assertEqual(resolved_url, endpoint)
                self.assertIs(bridge_obj, pool)
                mock_fallback.assert_not_called()
                closer()

                session = _new_registration_session(rotated_proxy, config=cfg)
                try:
                    self.assertEqual(session.proxies["http"], endpoint)
                    resp = session.get(f"http://127.0.0.1:{http_port}/ping", timeout=5)
                    self.assertEqual(resp.status_code, 200)
                    self.assertEqual(resp.content, b"ok")
                finally:
                    session.close()
                mock_fallback.assert_not_called()
        finally:
            httpd.shutdown()
            httpd.server_close()

            async def _shutdown():
                srv = holders.get("srv")
                if srv is not None:
                    srv.close()  # type: ignore[attr-defined]
                    await srv.wait_closed()  # type: ignore[attr-defined]

            fut = asyncio.run_coroutine_threadsafe(_shutdown(), loop)
            fut.result(timeout=3.0)
            loop.call_soon_threadsafe(loop.stop)
            up_thread.join(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
