"""Native ``proxy-pool-rs`` bridge plumbing: launcher, payload and traffic parsing.

2026-12-20 deep scan D6 follow-up. ``sms_tool/proxy/bridge.py`` keeps the Python
SOCKS5 relay (the fallback engine); the code that speaks to the native Tokio
binary — binary discovery, config payload assembly, process spawn/READY parsing,
and the ``/traffic`` snapshot shape — lives here so both the per-session
``LocalProxyBridge`` and the batch ``ProtocolProxyPoolBridge`` share one owner.

``engine=auto`` selects the native binary whenever it is built (both
``http(s)://`` and ``socks5://`` upstreams/hops are supported natively now);
the Python relay is only used for ``engine=python`` or when the binary is absent.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..kernel.native_loader import load_native_module
from .entry import ProxyEntry, _SOCKS_DEFAULT_PORT, _normalize_scheme, parse_proxy
from .pool import _ATYP_DOMAIN, _ATYP_IPV4, _ATYP_IPV6, UpstreamProxy

_HTTP_SCHEMES = {"http", "https"}
_HTTP_DEFAULT_PORT = 8080
_HOP_ENV_KEYS = ("GPT_PROXY_CHAIN_HOP", "PROXY_CHAIN_HOP")
_MAX_DEST_STATS = 512
_REPO_ROOT = Path(__file__).resolve().parents[2]
_DIRECT_HTTP_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

_NATIVE_PROXY_BRIDGE_PARSE = load_native_module(
    "sms-kernel-rs",
    "sms_kernel_rs.proxy_bridge_parse",
    "RUST_ANYTHING_UNIT_PROXY_BRIDGE_PARSE",
)
_NATIVE_ADDR_TYPE = getattr(_NATIVE_PROXY_BRIDGE_PARSE, "_addr_type", None)
_NATIVE_HOST_MATCHES_BLOCKED = getattr(_NATIVE_PROXY_BRIDGE_PARSE, "_host_matches_blocked", None)


def _format_host_port(host: str, port: int) -> str:
    clean = str(host or "").strip()
    if ":" in clean and not clean.startswith("["):
        return f"[{clean}]:{port}"
    return f"{clean}:{port}"


def _addr_type(host: str) -> int:
    if _NATIVE_ADDR_TYPE is not None and isinstance(host, str):
        return _NATIVE_ADDR_TYPE(host)
    try:
        socket.inet_aton(host)
        return _ATYP_IPV4
    except OSError:
        pass
    try:
        socket.inet_pton(socket.AF_INET6, host)
        return _ATYP_IPV6
    except OSError:
        return _ATYP_DOMAIN


def _default_port_for_scheme(scheme: str) -> int:
    return _HTTP_DEFAULT_PORT if scheme in _HTTP_SCHEMES else _SOCKS_DEFAULT_PORT


def _find_rust_bridge_binary(repo_root: Path = _REPO_ROOT) -> Path | None:
    """Return the compiled native Tokio ``proxy-pool-rs`` binary when present."""
    names = ("proxy-pool-rs.exe", "proxy-pool-rs") if os.name == "nt" else ("proxy-pool-rs", "proxy-pool-rs.exe")
    release_dir = repo_root / "native" / "proxy_pool_rs" / "target" / "release"
    for name in names:
        candidate = release_dir / name
        if candidate.is_file():
            return candidate
    return None


def _upstream_spec_dict(entry: ProxyEntry) -> dict[str, Any]:
    scheme = _normalize_scheme(entry.scheme) or "http"
    return {
        "host": entry.host,
        "port": int(entry.port or _default_port_for_scheme(scheme)),
        "username": entry.username,
        "password": entry.password,
        "label": entry.masked,
        "priority": 0,
        "scheme": scheme,
    }


def _parse_addr_port(addr_text: str) -> int:
    text = addr_text.strip()
    if not text or text == "none" or ":" not in text:
        return 0
    try:
        return int(text.rsplit(":", 1)[1])
    except ValueError:
        return 0


def _spawn_native_bridge(
    binary: Path, payload: dict[str, Any], *, label: str
) -> tuple[subprocess.Popen[bytes], int, int]:
    """Start the native ``proxy-pool-rs`` binary and wait for its ``READY`` line.

    Returns ``(proc, port, stats_port)``. On any failure the process is
    terminated and a ``RuntimeError`` naming ``label`` is raised, so both
    callers keep their own context in the message.
    """
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.Popen(
        [str(binary), "--config-stdin", "--print-ready"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    assert proc.stdin is not None and proc.stdout is not None
    try:
        proc.stdin.write(json.dumps(payload).encode("utf-8"))
        proc.stdin.close()
    except OSError:
        proc.kill()
        proc.wait(timeout=3)
        raise

    ready_line: list[bytes] = []

    def _read_ready() -> None:
        assert proc.stdout is not None
        try:
            ready_line.append(proc.stdout.readline())
        except OSError:
            pass

    reader_thread = threading.Thread(target=_read_ready, daemon=True)
    reader_thread.start()
    reader_thread.join(timeout=10.0)
    try:
        proc.stdout.close()
    except OSError:
        pass
    line = ready_line[0].decode("utf-8", errors="replace").strip() if ready_line else ""
    parts = line.split()
    port = _parse_addr_port(parts[1]) if len(parts) >= 2 and parts[0] == "READY" else 0
    if port <= 0:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise RuntimeError(f"proxy_bridge: {label} did not report READY ({line!r})")
    stats_port = _parse_addr_port(parts[2]) if len(parts) >= 3 else 0
    return proc, port, stats_port


def _as_upstream_proxy(entry: ProxyEntry) -> UpstreamProxy:
    scheme = _normalize_scheme(entry.scheme) or "http"
    return UpstreamProxy(
        host=entry.host,
        port=entry.port or _default_port_for_scheme(scheme),
        username=entry.username,
        password=entry.password,
        label=entry.masked,
        scheme=scheme,
    )


def _resolve_hop_proxy(hop_proxy: Any, *, allow_env: bool = False) -> ProxyEntry | None:
    """Normalize an explicit ``hop_proxy`` or optional environment chain hop."""
    if isinstance(hop_proxy, ProxyEntry):
        return hop_proxy
    raw = str(hop_proxy or "").strip() if hop_proxy is not None else ""
    if not raw and allow_env and hop_proxy is None:
        for key in _HOP_ENV_KEYS:
            candidate = str(os.environ.get(key) or "").strip()
            if candidate:
                raw = candidate
                break
    if not raw:
        return None
    parsed = parse_proxy(raw)
    if parsed is None:
        raise ValueError("proxy_bridge: invalid hop_proxy")
    return parsed


def _normalize_blocked_hosts(hosts: Any) -> tuple[str, ...]:
    if not hosts:
        return ()
    if isinstance(hosts, str):
        raw = [part.strip() for part in hosts.replace(",", "\n").splitlines()]
    else:
        raw = [str(part or "").strip() for part in hosts]
    cleaned: list[str] = []
    for item in raw:
        host = item.lower().strip(".")
        if host and host not in cleaned:
            cleaned.append(host)
    return tuple(cleaned)


def _host_matches_blocked(host: str, rules: tuple[str, ...]) -> bool:
    """Exact domain or subdomain-boundary match (never partial label prefix)."""
    if (
        _NATIVE_HOST_MATCHES_BLOCKED is not None
        and (host is None or isinstance(host, str))
        and isinstance(rules, (tuple, list))
    ):
        try:
            return _NATIVE_HOST_MATCHES_BLOCKED(host, rules)
        except TypeError:
            pass
    candidate = str(host or "").strip().lower().rstrip(".")
    if not candidate or not rules:
        return False
    return any(candidate == rule or candidate.endswith("." + rule) for rule in rules)


def build_native_payload(
    *,
    listen_host: str,
    listen_port: int,
    connect_timeout: float,
    connect_retries: int,
    upstreams: list[ProxyEntry] | tuple[ProxyEntry, ...],
    hop_proxy: ProxyEntry | None = None,
    blocked_hosts: tuple[str, ...] | list[str] = (),
    sticky_session_ttl: float | None = None,
) -> dict[str, Any]:
    """Assemble the stdin config payload shared by both bridges."""
    payload: dict[str, Any] = {
        "listen_host": listen_host,
        "listen_port": int(listen_port),
        "stats_host": "127.0.0.1",
        "stats_port": 0,
        "enable_stats": True,
        "health_check_interval": 0.0,
        "connect_timeout": float(connect_timeout),
        "connect_retries": int(connect_retries),
        "blocked_hosts": list(blocked_hosts),
        "print_ready": True,
        "upstreams": [_upstream_spec_dict(entry) for entry in upstreams],
    }
    if sticky_session_ttl is not None:
        payload["sticky_session_ttl"] = max(60.0, float(sticky_session_ttl))
    if isinstance(hop_proxy, ProxyEntry):
        payload["hop_proxy"] = _upstream_spec_dict(hop_proxy)
    return payload


def fetch_native_traffic(stats_port: int) -> dict[str, Any] | None:
    """GET ``/traffic`` from a running native bridge; ``None`` on any failure."""
    if stats_port <= 0:
        return None
    try:
        with _DIRECT_HTTP_OPENER.open(f"http://127.0.0.1:{stats_port}/traffic", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


@dataclass
class _DestinationStats:
    upload_bytes: int = 0
    download_bytes: int = 0
    connections: int = 0
    failed_connections: int = 0
    blocked_connections: int = 0
    retries: int = 0
    recovered_connections: int = 0

    @property
    def total_bytes(self) -> int:
        return self.upload_bytes + self.download_bytes


def traffic_snapshot_from_stats(stats: Mapping[str, "_DestinationStats"]) -> dict[str, Any]:
    """Aggregate per-destination counters into the credential-free traffic snapshot."""
    items = [
        {
            "target": target,
            "upload_bytes": stat.upload_bytes,
            "download_bytes": stat.download_bytes,
            "total_bytes": stat.total_bytes,
            "connections": stat.connections,
            "failed_connections": stat.failed_connections,
            "blocked_connections": stat.blocked_connections,
            "retries": stat.retries,
            "recovered_connections": stat.recovered_connections,
        }
        for target, stat in stats.items()
    ]
    items.sort(key=lambda row: (row["total_bytes"], row["blocked_connections"], row["connections"]), reverse=True)
    upload = sum(row["upload_bytes"] for row in items)
    download = sum(row["download_bytes"] for row in items)
    return {
        "upload_bytes": upload,
        "download_bytes": download,
        "total_bytes": upload + download,
        "connections": sum(row["connections"] for row in items),
        "failed_connections": sum(row["failed_connections"] for row in items),
        "blocked_connections": sum(row["blocked_connections"] for row in items),
        "connect_retry_count": sum(row["retries"] for row in items),
        "recovered_connection_count": sum(row["recovered_connections"] for row in items),
        "destinations": items,
    }
