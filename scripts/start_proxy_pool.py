#!/usr/bin/env python3
"""Start the proxy pool server (SOCKS5 listener, SOCKS5 *or* HTTP upstreams).

Usage:
    python scripts/start_proxy_pool.py
    python scripts/start_proxy_pool.py --port 18080 --stats-port 18081
    python scripts/start_proxy_pool.py --upstreams "socks5://127.0.0.1:7897,socks5://127.0.0.1:17912"

Upstreams come from ``--upstreams`` or, by default, the merged config shards
(``proxy.pool`` in proxy.json when the shard exists). If neither yields a
usable upstream the server exits with an error instead of silently serving a
hard-coded default.

Upstream scheme is per-entry: ``socks5``/``socks5h`` use the SOCKS5 handshake,
``http``/``https`` use an HTTP CONNECT tunnel. Clients always speak SOCKS5 to
the listener either way.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sms_tool.proxy.edge_probe import CHATGPT_LOGIN_PATH, DEFAULT_CHAT_BASE, edge_health  # noqa: E402
from sms_tool.proxy.entry import redact_proxy_url  # noqa: E402
from sms_tool.proxy.health import ProxyHealthTracker  # noqa: E402
from sms_tool.proxy.pool import UPSTREAM_SCHEMES, Socks5Server, UpstreamProxy  # noqa: E402
from sms_tool.proxy.registry import resolve_registration  # noqa: E402

logger = logging.getLogger("proxy_pool")


def _upstreams_from_proxy_cfg(cfg: dict) -> list[UpstreamProxy]:
    """Build upstreams from canonical ``proxy.lanes`` or legacy ``proxy.pool``."""
    canonical = resolve_registration(cfg)
    proxy_cfg = cfg.get("proxy")
    if not isinstance(proxy_cfg, dict):
        proxy_cfg = {}
    lanes = proxy_cfg.get("lanes")
    has_canonical_lane = isinstance(lanes, dict) and bool(lanes.get("protocol_registration"))
    raw_list: list = list(canonical) if (has_canonical_lane and canonical) else list(proxy_cfg.get("pool") or [])
    upstreams: list[UpstreamProxy] = []
    for entry in raw_list:
        if isinstance(entry, str):
            url, label, priority, username, password = entry.strip(), "", 0, "", ""
        elif isinstance(entry, dict):
            url = str(entry.get("url") or entry.get("proxy") or "").strip()
            label = str(entry.get("label") or "")
            try:
                priority = int(entry.get("priority") or 0)
            except (TypeError, ValueError):
                priority = 0
            username = str(entry.get("username") or "")
            password = str(entry.get("password") or "")
        else:
            logger.warning("Ignoring malformed proxy.pool entry: %r", entry)
            continue
        if not url:
            logger.warning("Ignoring proxy.pool entry without url: %r", entry)
            continue
        scheme = url.split("://", 1)[0].lower() if "://" in url else ""
        if scheme and scheme not in UPSTREAM_SCHEMES:
            logger.warning(
                "Skipping proxy.pool entry with an unsupported scheme (%s://): %s",
                scheme,
                redact_proxy_url(url),
            )
            continue
        try:
            upstream = UpstreamProxy.from_url(url, label=label, priority=priority)
        except ValueError as exc:
            logger.error("Refusing proxy.pool entry: %s", exc)
            continue
        if username:
            upstream.username = username
        if password:
            upstream.password = password
        upstreams.append(upstream)
    return upstreams


def _load_upstreams_from_str(upstream_str: str) -> list[UpstreamProxy]:
    upstreams = []
    for raw in upstream_str.split(","):
        url = raw.strip()
        if not url:
            continue
        upstreams.append(UpstreamProxy.from_url(url))
    return upstreams


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="SOCKS5 proxy pool server")
    p.add_argument("--host", default=None, help="Listen host (default: 127.0.0.1)")
    p.add_argument("--port", type=int, default=None, help="SOCKS5 listen port (default: 18080)")
    p.add_argument("--stats-port", type=int, default=None, help="HTTP stats port (default: 18081)")
    p.add_argument(
        "--stats-host",
        default=None,
        help=(
            "HTTP stats listen host (default: 127.0.0.1). Deliberately independent of "
            "--host: the endpoint is unauthenticated, so exposing the SOCKS5 listener "
            "on a LAN address must not expose the upstream inventory with it."
        ),
    )
    p.add_argument(
        "--upstreams",
        default=None,
        help="Comma-separated upstream URLs (socks5://, socks5h://, http://, https://)",
    )
    p.add_argument(
        "--hop-proxy",
        default=None,
        help="Optional first-hop relay URL chained before every upstream (rust engine)",
    )
    p.add_argument(
        "--blocked-hosts",
        default=None,
        help="Comma-separated domain/subdomain blocklist rejected with SOCKS5 0x02 (rust engine)",
    )
    p.add_argument("--health-interval", type=float, default=30.0, help="Health check interval (seconds)")
    p.add_argument(
        "--health-edge-probe",
        action="store_true",
        help=(
            "Verify the ChatGPT edge with a real HTTPS request instead of only "
            "completing a tunnel, so an exit Cloudflare answers with 403 is marked "
            "unhealthy. Off by default (the tunnel-only probe is unchanged)."
        ),
    )
    p.add_argument(
        "--health-timeout",
        type=float,
        default=None,
        help="Per-probe timeout (seconds; default 5 tunnel / 15 edge)",
    )
    p.add_argument("--connect-timeout", type=float, default=10.0, help="Upstream connect timeout (seconds)")
    p.add_argument(
        "--sticky-session-ttl",
        type=float,
        default=0.0,
        help=(
            "Pin a client that offers SOCKS5 username/password auth to one upstream for "
            "this many seconds (0 = disabled, per-connection round-robin)."
        ),
    )
    p.add_argument(
        "--engine",
        default="auto",
        choices=["auto", "rust", "python"],
        help=(
            "Proxy pool engine: 'rust' uses native Tokio binary (native/proxy_pool_rs), "
            "'python' uses asyncio Socks5Server, 'auto' prefers rust when built and compatible."
        ),
    )
    p.add_argument("--log-level", default="INFO", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return p.parse_args(argv)


def _find_rust_proxy_pool_binary(repo_root: Path = ROOT) -> Path | None:
    """Return the compiled native Tokio proxy-pool binary if present."""
    names = ("proxy-pool-rs.exe", "proxy-pool-rs") if os.name == "nt" else ("proxy-pool-rs", "proxy-pool-rs.exe")
    release_dir = repo_root / "native" / "proxy_pool_rs" / "target" / "release"
    for name in names:
        candidate = release_dir / name
        if candidate.is_file():
            return candidate
    return None


def _edge_probe_target() -> tuple[str, str]:
    """``(host, path)`` the Rust edge probe requests, from the Python owner constants."""
    return urlparse(DEFAULT_CHAT_BASE).hostname or "chatgpt.com", CHATGPT_LOGIN_PATH


def _can_use_rust_engine(
    args: argparse.Namespace,
    upstreams: list[UpstreamProxy],
    *,
    binary: Path | None = None,
) -> tuple[bool, str]:
    """Return ``(usable, reason)`` for running the native Tokio proxy pool.

    Both former gaps are closed (2026-12-20 D6): the Rust engine performs the
    edge probe natively over TLS and dials ``https://`` upstreams/hops with TLS
    before their CONNECT handshake. Only a missing binary forces the Python
    fallback.
    """
    _ = args, upstreams
    resolved = binary if binary is not None else _find_rust_proxy_pool_binary()
    if resolved is None or not resolved.is_file():
        return False, "native/proxy_pool_rs binary not built"
    return True, ""


def _build_rust_config_payload(
    *,
    host: str,
    port: int,
    stats_host: str,
    stats_port: int,
    health_interval: float,
    health_timeout: float,
    connect_timeout: float,
    sticky_ttl: float,
    upstreams: list[UpstreamProxy],
    hop_proxy: UpstreamProxy | None = None,
    blocked_hosts: list[str] | tuple[str, ...] = (),
    health_edge_probe: bool = False,
) -> dict:
    edge_host, edge_path = _edge_probe_target()
    payload: dict = {
        "listen_host": host,
        "listen_port": int(port),
        "stats_host": stats_host,
        "stats_port": int(stats_port),
        "health_check_interval": float(health_interval),
        "health_check_timeout": float(health_timeout),
        "connect_timeout": float(connect_timeout),
        "sticky_session_ttl": float(sticky_ttl),
        "health_edge_probe": bool(health_edge_probe),
        "health_edge_target_host": edge_host,
        "health_edge_target_path": edge_path,
        "blocked_hosts": [str(h).strip() for h in blocked_hosts if str(h).strip()],
        "upstreams": [
            {
                "host": u.host,
                "port": int(u.port),
                "username": u.username,
                "password": u.password,
                "label": u.label,
                "priority": int(u.priority),
                "scheme": u.scheme or "socks5",
            }
            for u in upstreams
        ],
    }
    if hop_proxy is not None:
        payload["hop_proxy"] = {
            "host": hop_proxy.host,
            "port": int(hop_proxy.port),
            "username": hop_proxy.username,
            "password": hop_proxy.password,
            "label": hop_proxy.label,
            "priority": int(hop_proxy.priority),
            "scheme": hop_proxy.scheme or "socks5",
        }
    return payload


def _run_rust_proxy_pool(binary: Path, payload: dict) -> int:
    """Launch ``proxy-pool-rs --config-stdin`` with credentials kept out of argv."""
    proc = subprocess.Popen(
        [str(binary), "--config-stdin"],
        stdin=subprocess.PIPE,
    )
    assert proc.stdin is not None
    try:
        proc.stdin.write(json.dumps(payload).encode("utf-8"))
        proc.stdin.close()
        return int(proc.wait())
    except KeyboardInterrupt:
        logger.info("Interrupted; stopping native Rust proxy pool...")
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        return 0


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s [%(name)s] %(levelname)s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )

    if args.upstreams:
        upstreams = _load_upstreams_from_str(args.upstreams)
        health_cfg: dict = {}
    else:
        from sms_tool.config import ConfigError, load_merged_config

        try:
            health_cfg = load_merged_config() or {}
        except (ConfigError, OSError, ValueError, TypeError) as exc:
            logger.error("Failed to load config shards: %s", exc)
            sys.exit(1)
        upstreams = _upstreams_from_proxy_cfg(health_cfg)

    if not upstreams:
        logger.error(
            'No usable upstreams configured. Pass --upstreams "socks5://host:port,..." '
            "or add proxy.pool entries to the proxy shard (proxy.json). "
            "Supported upstream schemes: %s.",
            ", ".join(UPSTREAM_SCHEMES),
        )
        sys.exit(1)

    host = args.host or "127.0.0.1"
    port = args.port or 18080
    stats_port = 18081 if args.stats_port is None else args.stats_port
    stats_host = args.stats_host or "127.0.0.1"
    health_interval = args.health_interval or 30.0
    health_timeout = args.health_timeout or (15.0 if args.health_edge_probe else 5.0)
    edge_probe = edge_health if args.health_edge_probe else None
    connect_timeout = args.connect_timeout or 10.0
    sticky_ttl = args.sticky_session_ttl or 0.0

    hop_proxy_raw = str(getattr(args, "hop_proxy", None) or "").strip()
    hop_proxy = UpstreamProxy.from_url(hop_proxy_raw) if hop_proxy_raw else None
    blocked_hosts_raw = str(getattr(args, "blocked_hosts", None) or "").strip()
    blocked_hosts = [part.strip() for part in blocked_hosts_raw.split(",") if part.strip()]

    engine = getattr(args, "engine", "auto") or "auto"
    rust_bin = _find_rust_proxy_pool_binary()
    rust_ok, rust_reason = _can_use_rust_engine(args, upstreams, binary=rust_bin)
    if engine == "rust" and not rust_ok:
        logger.error("Cannot start Rust proxy pool engine: %s", rust_reason)
        sys.exit(1)
    if engine in {"rust", "auto"} and rust_ok and rust_bin is not None:
        logger.info(
            "Proxy pool config (engine=rust-tokio): host=%s port=%d stats=%s:%d upstreams=%d",
            host,
            port,
            stats_host,
            stats_port,
            len(upstreams),
        )
        for u in upstreams:
            logger.info("  upstream: %s [%s] user=%s", u.label, u.addr, "***" if u.username else "-")
        payload = _build_rust_config_payload(
            host=host,
            port=port,
            stats_host=stats_host,
            stats_port=stats_port,
            health_interval=health_interval,
            health_timeout=health_timeout,
            connect_timeout=connect_timeout,
            sticky_ttl=sticky_ttl,
            upstreams=upstreams,
            hop_proxy=hop_proxy,
            blocked_hosts=blocked_hosts,
            health_edge_probe=bool(getattr(args, "health_edge_probe", False)),
        )
        rc = _run_rust_proxy_pool(rust_bin, payload)
        if rc != 0:
            sys.exit(rc)
        return
    if hop_proxy is not None or blocked_hosts:
        logger.error("--hop-proxy and --blocked-hosts require the native Rust proxy pool engine (%s)", rust_reason)
        sys.exit(1)
    if engine == "auto" and rust_reason:
        logger.info("Using Python proxy pool engine (%s)", rust_reason)

    health_tracker = ProxyHealthTracker(health_cfg)

    server = Socks5Server(
        listen_host=host,
        listen_port=port,
        upstreams=upstreams,
        stats_port=stats_port,
        stats_host=stats_host,
        health_check_interval=health_interval,
        health_check_timeout=health_timeout,
        connect_timeout=connect_timeout,
        health_tracker=health_tracker,
        sticky_session_ttl=sticky_ttl,
        edge_probe=edge_probe,
    )

    logger.info(
        "Proxy pool config: host=%s port=%d stats=%s:%d upstreams=%d",
        host,
        port,
        stats_host,
        stats_port,
        len(upstreams),
    )
    for u in upstreams:
        logger.info("  upstream: %s [%s] user=%s", u.label, u.addr, "***" if u.username else "-")

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGINT, server.request_shutdown)
            loop.add_signal_handler(signal.SIGTERM, server.request_shutdown)
        except NotImplementedError:
            logger.debug("asyncio signal handlers unavailable on this platform; relying on KeyboardInterrupt")
        await server.run()

    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        logger.info("Interrupted")


if __name__ == "__main__":
    main()
