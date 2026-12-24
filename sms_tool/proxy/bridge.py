"""In-process local proxy bridge backed by the native ``proxy-pool-rs`` binary.

Given an upstream proxy (http/https/socks5, optionally authenticated) — and
optionally a first-hop relay ``hop_proxy`` (for example a local Clash/Xray
SOCKS5/HTTP listener when the host cannot dial an overseas residential proxy
directly) — :class:`LocalProxyBridge` spawns the native Tokio ``proxy-pool-rs``
process, which exposes a local ``socks5h://127.0.0.1:<port>`` endpoint that
browser sessions (nodriver / Playwright / Camoucat / manual config) can point
to without caring about the upstream format, hop chaining, or credentials.

The Python ``asyncio`` relay engine and ``sms_tool/proxy/pool.py`` were removed:
all bridging runs in the native Rust binary. The legacy ``engine="python"`` value
(and ``GPT_PROXY_BRIDGE_ENGINE=python``) is accepted for compatibility and
selects the native engine. Build the binary with::

    cargo build --release --manifest-path native/proxy_pool_rs/Cargo.toml

Usage::

    from sms_tool.proxy.entry import parse_proxy
    from sms_tool.proxy.bridge import LocalProxyBridge

    with LocalProxyBridge(
        upstream=parse_proxy("host:port:user:pass"),
        hop_proxy=parse_proxy("socks5://127.0.0.1:7890"),
    ) as bridge:
        browser_url = bridge.local_url   # "socks5h://127.0.0.1:12345"
        ...
    # bridge auto-stopped on context exit
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import subprocess
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from .entry import ProxyEntry, _normalize_scheme, parse_proxy, strip_session_id

logger = logging.getLogger("proxy_bridge")

_HOP_ENV_KEYS = ("GPT_PROXY_CHAIN_HOP", "PROXY_CHAIN_HOP")
_BRIDGE_ENGINE_ENV_KEYS = ("GPT_PROXY_BRIDGE_ENGINE", "PROXY_BRIDGE_ENGINE")

# Native bridge plumbing (launcher / payload / traffic parsing) lives in
# ``bridge_native``; each name is re-exported here so historical imports and
# test patches on ``sms_tool.proxy.bridge.<name>`` keep working.
from .bridge_native import (  # noqa: E402
    _MAX_DEST_STATS as _MAX_DEST_STATS,
    _DestinationStats as _DestinationStats,
    _addr_type as _addr_type,
    _default_port_for_scheme as _default_port_for_scheme,
    _find_rust_bridge_binary as _find_rust_bridge_binary,
    _format_host_port as _format_host_port,
    _host_matches_blocked as _host_matches_blocked,
    _normalize_blocked_hosts as _normalize_blocked_hosts,
    _parse_addr_port as _parse_addr_port,
    _resolve_hop_proxy as _resolve_hop_proxy,
    _spawn_native_bridge as _spawn_native_bridge,
    _upstream_spec_dict as _upstream_spec_dict,
    build_native_payload as build_native_payload,
    fetch_native_traffic as fetch_native_traffic,
    traffic_snapshot_from_stats as traffic_snapshot_from_stats,
)


@dataclass
class LocalProxyBridge:
    """Expose a single upstream proxy as a local native SOCKS5 endpoint.

    Two lifecycle modes are supported, both backed by the native ``proxy-pool-rs``
    child process (neither starts a Python asyncio server):

    - **async** (inside an existing event loop, e.g. a nodriver ``uc.loop()``):
      ``await bridge.async_start()`` … ``await bridge.async_stop()``, or the
      ``async with`` context manager. Process spawn/teardown runs via
      ``asyncio.to_thread`` so the caller's loop is never blocked.
    - **sync** (standalone / CLI / tests): ``bridge.start()`` … ``bridge.stop()``
      or the ``with`` context manager.
    """

    upstream: ProxyEntry | None = None
    hop_proxy: ProxyEntry | str | None = None
    listen_host: str = "127.0.0.1"
    listen_port: int = 0  # 0 => pick a free port
    connect_timeout: float = 10.0
    blocked_hosts: tuple[str, ...] = ()
    connect_retries: int = 0
    engine: str = ""

    _port: int = field(default=0, init=False, repr=False)
    _native_proc: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _native_stats_port: int = field(default=0, init=False, repr=False)
    _final_traffic: dict[str, Any] | None = field(default=None, init=False, repr=False)
    _stats_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _dest_stats: dict[str, _DestinationStats] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        self.blocked_hosts = _normalize_blocked_hosts(self.blocked_hosts)
        self.connect_retries = max(0, min(int(self.connect_retries or 0), 3))
        raw_engine = str(self.engine or "").strip().lower()
        if not raw_engine:
            for key in _BRIDGE_ENGINE_ENV_KEYS:
                candidate = str(os.environ.get(key) or "").strip().lower()
                if candidate:
                    raw_engine = candidate
                    break
        if raw_engine not in {"auto", "rust", "python"}:
            raw_engine = "auto"
        # Legacy "python" selects the native engine now that the Python relay is gone.
        self.engine = "auto" if raw_engine == "python" else raw_engine
        if isinstance(self.upstream, str):
            parsed_upstream = parse_proxy(self.upstream)
            if parsed_upstream is None:
                raise ValueError("proxy_bridge: invalid upstream proxy")
            self.upstream = parsed_upstream
        self.hop_proxy = _resolve_hop_proxy(self.hop_proxy, allow_env=False)

    def _select_native_binary(self) -> Any:
        """Native ``proxy-pool-rs`` binary; raises when it has not been built."""
        binary = _find_rust_bridge_binary()
        if binary is None:
            raise RuntimeError(
                "proxy_bridge: native/proxy_pool_rs binary not built "
                "(run: cargo build --release --manifest-path native/proxy_pool_rs/Cargo.toml)"
            )
        return binary

    def _build_native_payload(self) -> dict[str, Any]:
        assert isinstance(self.upstream, ProxyEntry)
        hop = self.hop_proxy if isinstance(self.hop_proxy, ProxyEntry) else None
        return build_native_payload(
            listen_host=self.listen_host,
            listen_port=self.listen_port,
            connect_timeout=self.connect_timeout,
            connect_retries=self.connect_retries,
            upstreams=[self.upstream],
            hop_proxy=hop,
            blocked_hosts=self.blocked_hosts,
        )

    def _fetch_native_traffic(self) -> dict[str, Any] | None:
        return fetch_native_traffic(self._native_stats_port)

    def _start_native(self, binary: Any, mode_label: str) -> int:
        proc, port, stats_port = _spawn_native_bridge(binary, self._build_native_payload(), label="native rust binary")
        self._native_proc = proc
        self._port = port
        self._native_stats_port = stats_port
        self._final_traffic = None
        logger.info(
            "proxy_bridge listening on %s:%s -> %s (%s, rust-tokio)",
            self.listen_host,
            self._port,
            self._route_label(),
            mode_label,
        )
        return self._port

    def _stop_native(self) -> None:
        proc = self._native_proc
        if proc is None:
            return
        snapshot = self._fetch_native_traffic()
        if snapshot is not None:
            self._final_traffic = snapshot
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        except OSError:
            pass
        self._native_proc = None
        self._native_stats_port = 0
        self._port = 0
        logger.info("proxy_bridge stopped (rust-tokio)")

    def _route_label(self) -> str:
        upstream = self.upstream
        upstream_label = upstream.masked if isinstance(upstream, ProxyEntry) else "<none>"
        if isinstance(self.hop_proxy, ProxyEntry):
            return f"hop {self.hop_proxy.masked} -> upstream {upstream_label}"
        return f"upstream {upstream_label}"

    def _dest_entry(self, target: str) -> _DestinationStats:
        entry = self._dest_stats.get(target)
        if entry is None:
            if len(self._dest_stats) >= _MAX_DEST_STATS:
                oldest_key = next(iter(self._dest_stats))
                self._dest_stats.pop(oldest_key, None)
            entry = _DestinationStats()
            self._dest_stats[target] = entry
        return entry

    def traffic_snapshot(self) -> dict[str, Any]:
        """Credential-free per-destination transport bytes and block/retry counters."""
        if self._native_proc is not None:
            live = self._fetch_native_traffic()
            if live is not None:
                return live
        if self._final_traffic is not None:
            return dict(self._final_traffic)
        with self._stats_lock:
            stats = dict(self._dest_stats)
        return traffic_snapshot_from_stats(stats)

    async def async_start(self) -> int:
        """Start the native bridge process off-loop and return its SOCKS5 port."""
        if self._native_proc is not None:
            return self._port
        if self.upstream is None:
            raise RuntimeError("proxy_bridge: no upstream proxy configured")
        native_bin = self._select_native_binary()
        return await asyncio.to_thread(self._start_native, native_bin, "async")

    async def async_stop(self) -> None:
        """Stop the native bridge process without touching the caller's loop."""
        if self._native_proc is not None:
            await asyncio.to_thread(self._stop_native)

    async def __aenter__(self) -> "LocalProxyBridge":
        await self.async_start()
        return self

    async def __aexit__(self, *exc) -> None:
        await self.async_stop()

    def start(self) -> int:
        """Start the native bridge process and return its local SOCKS5 port.

        The native process is independent of Python event loops, so this is safe
        to call from threads that already run a loop (Playwright sync API, pooled
        browser drivers).
        """
        if self._native_proc is not None:
            return self._port
        if self.upstream is None:
            raise RuntimeError("proxy_bridge: no upstream proxy configured")
        native_bin = self._select_native_binary()
        return self._start_native(native_bin, "sync")

    @property
    def local_url(self) -> str:
        """``socks5h://127.0.0.1:<port>`` for the browser to point to."""
        if not self._port:
            raise RuntimeError("proxy_bridge: not started")
        return f"socks5h://{_format_host_port(self.listen_host, self._port)}"

    def stop(self) -> None:
        """Stop the native bridge process (no-op if not running)."""
        self._stop_native()

    def __enter__(self) -> "LocalProxyBridge":
        self.start()
        return self

    def __exit__(self, *_exc) -> None:
        self.stop()


# ──────────────────── browser-facing helpers ──────────────────────────────────
#
# Browsers (Chromium / nodriver / Camoucat) cannot consume a SOCKS5 proxy with
# embedded credentials, and they also drop the socks5h remote-DNS semantics.
# These helpers bridge an arbitrary upstream proxy (and optional first-hop
# chain relay) to a local ``socks5h://127.0.0.1:<port>`` that any browser can
# use, restoring remote DNS.


def needs_bridge(proxy: Any, *, hop_proxy: Any = None) -> bool:
    """True when ``proxy`` must be bridged for browser consumption.

    Bridging is needed when the proxy carries credentials, is http(s), or is
    chained through a first-hop relay ``hop_proxy`` — none of which a browser
    can consume directly as a SOCKS proxy.
    """
    if not str(proxy or "").strip():
        return False
    entry = parse_proxy(proxy)
    if entry is None:
        return False
    if _resolve_hop_proxy(hop_proxy, allow_env=True) is not None:
        return True
    if entry.username:
        return True
    return entry.scheme in {"http", "https"}


def open_browser_proxy_bridge(
    proxy: Any,
    *,
    hop_proxy: Any = None,
    blocked_hosts: tuple[str, ...] | list[str] = (),
    connect_retries: int = 0,
    force_bridge: bool = False,
) -> tuple[str, Any, LocalProxyBridge | None]:
    """Return ``(browser_proxy_url, closer, bridge)`` for synchronous callers.

    When ``force_bridge`` is True (for example when browser data-saver host
    blocking or proxy-level traffic accounting is active), or when ``hop_proxy``
    is configured, even credential-free SOCKS5 proxies are routed through
    :class:`LocalProxyBridge`.
    """
    value = str(proxy or "").strip()
    if not value:
        return "", _noop, None
    entry = parse_proxy(value)
    if entry is None:
        return value, _noop, None
    resolved_hop = _resolve_hop_proxy(hop_proxy, allow_env=True)
    if not force_bridge and resolved_hop is None and not entry.username and entry.scheme in {"socks5", "socks5h"}:
        if entry.scheme == "socks5":
            return entry.url, _noop, None
        return value, _noop, None
    bridge = LocalProxyBridge(
        upstream=entry,
        hop_proxy=resolved_hop,
        blocked_hosts=_normalize_blocked_hosts(blocked_hosts),
        connect_retries=connect_retries,
    )
    bridge.start()
    return bridge.local_url, bridge.stop, bridge


def proxy_for_browser(
    proxy: Any,
    *,
    env_prefix: str = "PROXY",
    hop_proxy: Any = None,
    blocked_hosts: tuple[str, ...] | list[str] = (),
    connect_retries: int = 0,
    force_bridge: bool = False,
) -> tuple[str, Any]:
    """Return ``(browser_proxy_url, closer)`` for a synchronous caller.

    ``closer()`` stops any bridge that was started (no-op if none).  The caller
    must invoke ``closer()`` when the browser session is finished.
    """
    del env_prefix
    url, closer, _bridge = open_browser_proxy_bridge(
        proxy,
        hop_proxy=hop_proxy,
        blocked_hosts=blocked_hosts,
        connect_retries=connect_retries,
        force_bridge=force_bridge,
    )
    return url, closer


async def async_proxy_for_browser(
    proxy: Any,
    *,
    env_prefix: str = "PROXY",
    hop_proxy: Any = None,
) -> tuple[str, Any]:
    """Async variant of :func:`proxy_for_browser` for use inside a running loop.

    ``closer`` is an awaitable coroutine function that stops the bridge.
    """
    del env_prefix
    value = str(proxy or "").strip()
    if not value:
        return "", _noop_async
    entry = parse_proxy(value)
    if entry is None:
        return value, _noop_async
    resolved_hop = _resolve_hop_proxy(hop_proxy, allow_env=True)
    if resolved_hop is None and not entry.username and entry.scheme in {"socks5", "socks5h"}:
        if entry.scheme == "socks5":
            return entry.url, _noop_async
        return value, _noop_async

    bridge = LocalProxyBridge(upstream=entry, hop_proxy=resolved_hop)
    await bridge.async_start()
    return bridge.local_url, bridge.async_stop


def _noop() -> None:
    """No-op closer (no bridge was started)."""


async def _noop_async() -> None:
    """No-op async closer (no bridge was started)."""


_PROTOCOL_POOL_LOCK = threading.Lock()
_ACTIVE_PROTOCOL_POOLS: list[ProtocolProxyPoolBridge] = []


def _encode_pin_token(value: str) -> str:
    if not value:
        return "~"
    return base64.urlsafe_b64encode(value.encode("utf-8")).decode("ascii").rstrip("=")


def _schemes_share_pool_transport(left: str, right: str) -> bool:
    if left == right:
        return True
    socks = {"socks5", "socks5h"}
    return left in socks and right in socks


@dataclass
class ProtocolProxyPoolBridge:
    """Batch-scoped shared ``proxy-pool-rs`` listener with strict per-upstream ``pin-<idx>`` routing.

    One Tokio listener multiplexes every protocol worker over loopback ``127.0.0.1:<port>`` while
    ``socks5h://pin-<idx>:sticky@127.0.0.1:<port>`` pins each account strictly to its own leased
    upstream slot (never leaking traffic across accounts) with bounded Tokio connect retries.
    """

    proxies: tuple[str, ...] = ()
    hop_proxy: ProxyEntry | str | None = None
    listen_host: str = "127.0.0.1"
    listen_port: int = 0
    connect_timeout: float = 10.0
    connect_retries: int = 2
    sticky_session_ttl: float = 3600.0
    engine: str = "auto"

    _entries: list[ProxyEntry] = field(default_factory=list, init=False, repr=False)
    _index_by_key: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _template_index_by_key: dict[str, int] = field(default_factory=dict, init=False, repr=False)
    _native_proc: subprocess.Popen[bytes] | None = field(default=None, init=False, repr=False)
    _port: int = field(default=0, init=False, repr=False)
    _native_stats_port: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        self.connect_retries = max(0, min(int(self.connect_retries or 0), 3))
        if str(self.engine or "").strip().lower() == "python":
            self.engine = "auto"
        self.hop_proxy = _resolve_hop_proxy(self.hop_proxy, allow_env=True)
        seen_urls: dict[str, int] = {}
        for raw in self.proxies or ():
            text = str(raw or "").strip()
            if not text:
                continue
            entry = parse_proxy(text)
            if entry is None:
                continue
            canonical = entry.url
            idx = seen_urls.get(canonical)
            if idx is None:
                idx = len(self._entries)
                self._entries.append(entry)
                seen_urls[canonical] = idx
            self._index_by_key[canonical] = idx
            self._index_by_key[text] = idx
            template_key = strip_session_id(canonical)
            if template_key and template_key not in self._template_index_by_key:
                self._template_index_by_key[template_key] = idx

    @property
    def is_running(self) -> bool:
        return self._native_proc is not None and self._native_proc.poll() is None and self._port > 0

    @property
    def port(self) -> int:
        return self._port

    def start(self) -> int:
        if self.is_running:
            return self._port
        if not self._entries:
            return 0
        binary = _find_rust_bridge_binary()
        if binary is None:
            raise RuntimeError("proxy_bridge: native/proxy_pool_rs binary not built")
        payload = build_native_payload(
            listen_host=self.listen_host,
            listen_port=self.listen_port,
            connect_timeout=self.connect_timeout,
            connect_retries=self.connect_retries,
            upstreams=self._entries,
            hop_proxy=self.hop_proxy if isinstance(self.hop_proxy, ProxyEntry) else None,
            sticky_session_ttl=self.sticky_session_ttl,
        )
        proc, port, stats_port = _spawn_native_bridge(binary, payload, label="protocol pool rust binary")
        self._native_proc = proc
        self._port = port
        self._native_stats_port = stats_port
        logger.info(
            "protocol proxy_pool_rs bridge listening on %s:%s (upstreams=%d, retries=%d)",
            self.listen_host,
            self._port,
            len(self._entries),
            self.connect_retries,
        )
        return self._port

    def endpoint_for(self, proxy: Any) -> str:
        """Return ``socks5h://pin-<idx>[@override]:...@127.0.0.1:<port>`` when ``proxy`` is hosted here."""
        if not self.is_running:
            return ""
        raw = str(proxy or "").strip()
        if not raw:
            return ""
        host = (
            f"[{self.listen_host}]"
            if ":" in self.listen_host and not self.listen_host.startswith("[")
            else self.listen_host
        )
        idx = self._index_by_key.get(raw)
        parsed: ProxyEntry | None = None
        if idx is None:
            parsed = parse_proxy(raw)
            if parsed is not None:
                idx = self._index_by_key.get(parsed.url)
        if idx is not None:
            return f"socks5h://pin-{idx}:sticky@{host}:{self._port}"
        if parsed is None:
            return ""
        scheme = _normalize_scheme(parsed.scheme) or "http"
        template_idx = self._template_index_by_key.get(strip_session_id(parsed.url))
        if template_idx is None:
            return ""
        template = self._entries[template_idx]
        t_scheme = _normalize_scheme(template.scheme) or "http"
        if (
            not _schemes_share_pool_transport(t_scheme, scheme)
            or template.host.lower() != parsed.host.lower()
            or int(template.port or _default_port_for_scheme(t_scheme))
            != int(parsed.port or _default_port_for_scheme(scheme))
        ):
            return ""
        if scheme in {"socks5", "socks5h"} and (
            len(parsed.username.encode("utf-8")) > 255 or len(parsed.password.encode("utf-8")) > 255
        ):
            return ""
        uname_token = (
            f"pin-{template_idx}"
            if parsed.username == template.username
            else f"pin-{template_idx}.{_encode_pin_token(parsed.username)}"
        )
        pwd_token = "sticky" if parsed.password == template.password else f"p.{_encode_pin_token(parsed.password)}"
        if len(uname_token) > 255 or len(pwd_token) > 255:
            return ""
        return f"socks5h://{uname_token}:{pwd_token}@{host}:{self._port}"

    def stop(self) -> None:
        proc = self._native_proc
        if proc is None:
            return
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        except OSError:
            pass
        self._native_proc = None
        self._native_stats_port = 0
        self._port = 0

    def __enter__(self) -> ProtocolProxyPoolBridge:
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


@contextlib.contextmanager
def protocol_proxy_pool_scope(
    proxies: Iterable[str] | None,
    *,
    hop_proxy: Any = None,
    connect_retries: int = 2,
    engine: str = "auto",
):
    """Run a batch-scoped ``ProtocolProxyPoolBridge`` shared across protocol worker threads."""
    candidates = tuple(str(item or "").strip() for item in (proxies or ()) if str(item or "").strip())
    if not candidates:
        yield None
        return
    pool = ProtocolProxyPoolBridge(
        proxies=candidates,
        hop_proxy=hop_proxy,
        connect_retries=connect_retries,
        engine=engine,
    )
    started = 0
    try:
        started = pool.start()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.warning("protocol proxy_pool_rs batch listener unavailable, falling back per session: %s", exc)
    if started <= 0:
        pool.stop()
        yield None
        return
    with _PROTOCOL_POOL_LOCK:
        _ACTIVE_PROTOCOL_POOLS.append(pool)
    try:
        yield pool
    finally:
        with _PROTOCOL_POOL_LOCK:
            if pool in _ACTIVE_PROTOCOL_POOLS:
                _ACTIVE_PROTOCOL_POOLS.remove(pool)
        pool.stop()


def resolve_protocol_proxy_bridge(
    proxy: Any,
    *,
    hop_proxy: Any = None,
    connect_retries: int = 2,
) -> tuple[str, Callable[[], None], Any]:
    """Route ``proxy`` through an active batch ``ProtocolProxyPoolBridge`` or a per-session ``LocalProxyBridge``."""
    value = str(proxy or "").strip()
    if not value:
        return "", _noop, None
    if hop_proxy is None:
        with _PROTOCOL_POOL_LOCK:
            pools = list(reversed(_ACTIVE_PROTOCOL_POOLS))
        for pool in pools:
            pinned = pool.endpoint_for(value)
            if pinned:
                return pinned, _noop, pool
    return open_browser_proxy_bridge(
        value,
        hop_proxy=hop_proxy,
        connect_retries=connect_retries,
        force_bridge=True,
    )
