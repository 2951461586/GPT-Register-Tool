"""Small process-shared health tracker for registration proxy candidates."""

from __future__ import annotations

import json
import hashlib
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit

from ..kernel.native_loader import load_native_module
from ..kernel.paths import runtime_file
from ..kernel.state_file import read_state_file, update_state_file, write_state_file
from .entry import strip_session_id

_NATIVE_PROXY_HEALTH = load_native_module(
    "sms-kernel-rs", "sms_kernel_rs.proxy_health_rank", "RUST_ANYTHING_UNIT_PROXY_HEALTH_RANK"
)
_NATIVE_PROXY_HEALTH_KEY = getattr(_NATIVE_PROXY_HEALTH, "proxy_health_key", None)
_NATIVE_PROXY_HEALTH_TEMPLATE_KEY = getattr(_NATIVE_PROXY_HEALTH, "proxy_health_template_key", None)
_NATIVE_RANK_PROXIES = getattr(_NATIVE_PROXY_HEALTH, "rank_proxies", None)


_FILE_LOCK = threading.Lock()

# Additive-smoothing prior for the success rate used by ``ProxyHealthTracker.rank``.
# 1 == Laplace. See the ``rank`` docstring for why the raw ratio is not enough.
_SMOOTHING_PRIOR = 1.0
#: Cooldown tiers by failure evidence. A bad credential is not a transient
#: timeout: it stays quarantined for 30 minutes, a Cloudflare/challenge verdict
#: for 10, a transport drop for a minute. The first cooldown (3rd failure) uses
#: the tier's base; every later consecutive failure doubles it up to the cap.
_COOLDOWN_TIERS: tuple[tuple[tuple[str, ...], float], ...] = (
    (("407", "401", "proxy authentication", "invalid_auth", "invalid credentials", "credential"), 1800.0),
    (("403", "429", "challenge", "cloudflare", "forbidden", "blocked", "cf-"), 600.0),
    (("timeout", "timed out", "timed_out", "502", "503", "504", "tunnel", "reset", "eof", "ssl"), 60.0),
)
_COOLDOWN_DEFAULT_SECONDS = 120.0
_COOLDOWN_MAX_SECONDS = 1800.0
#: Idle rows older than 24h decay so ancient failures do not permanently poison
#: a recovered residential gateway.
_DECAY_WINDOW_SECONDS = 86_400.0
#: Idle non-cooling proxy rows untouched for 7 days are pruned automatically on
#: write so retired gateway sessions do not accumulate unboundedly.
_STALE_ROW_TTL_SECONDS = 7 * 86_400.0


class ProxyHealthTracker:
    """Persist bounded success/failure counters without proxy credentials."""

    def __init__(self, config: Mapping | None = None, *, path: Path | None = None):
        self._path = path or runtime_file(config or {}, "registration_proxy_health.json")
        self._lock = threading.Lock()

    @staticmethod
    def _endpoint_key(proxy: str) -> str:
        parsed = urlsplit(str(proxy or ""))
        try:
            port = int(parsed.port or 0)
        except (TypeError, ValueError):
            port = 0
        return f"{(parsed.hostname or '').lower()}:{port}"

    @classmethod
    def key(cls, proxy: str) -> str:
        """Exact per-session opaque key (used by ``AsnRegistry`` where distinct
        sticky sessions on one gateway can exit through different ASNs)."""
        if _NATIVE_PROXY_HEALTH_KEY is not None and isinstance(proxy, str):
            return str(_NATIVE_PROXY_HEALTH_KEY(proxy))
        parsed = urlsplit(str(proxy or ""))
        base = cls._endpoint_key(proxy)
        username = str(parsed.username or "").strip()
        password = str(parsed.password or "").strip()
        if username or password:
            cred_identity = f"{username}:{password}" if password else username
            sid_hash = hashlib.sha256(cred_identity.encode("utf-8")).hexdigest()[:10]
            return f"{base}#sid-{sid_hash}"
        return base

    @classmethod
    def template_key(cls, proxy: str) -> str:
        """Session-stripped template key for bounded health tracking and ranking."""
        if _NATIVE_PROXY_HEALTH_TEMPLATE_KEY is not None and isinstance(proxy, str):
            return str(_NATIVE_PROXY_HEALTH_TEMPLATE_KEY(proxy))
        canonical = strip_session_id(str(proxy or "")) or str(proxy or "")
        return cls.key(canonical)

    def _read(self) -> dict[str, dict[str, Any]]:
        return cast(dict[str, dict[str, Any]], read_state_file(self._path))

    @staticmethod
    def _prune_stale(data: dict[str, dict[str, Any]], now: float) -> None:
        cutoff = now - _STALE_ROW_TTL_SECONDS
        stale = [
            key
            for key, row in data.items()
            if isinstance(row, Mapping)
            and float(row.get("cooldown_until") or 0) <= now
            and float(row.get("updated_at") or 0) <= cutoff
        ]
        for key in stale:
            data.pop(key, None)

    def _write(self, data: dict[str, dict[str, Any]]) -> None:
        # ``record`` writes through ``update_state_file`` (which holds both locks
        # across its read-modify-write), so nothing calls this directly today;
        # kept for the patch surface the tests use.
        write_state_file(self._path, data, compact=True, locked=False)

    def record(self, proxy: str, *, ok: bool, error: str = "") -> None:
        key = self.template_key(proxy)
        if key == ":0":
            return

        # Persist both the gateway aggregate and the exact sticky-session row.
        # Ranking needs the aggregate success rate, but a cooling session must
        # not be selected merely because a sibling session on the same endpoint
        # is healthy.
        keys = [key]
        for extra in (self.key(proxy), self._endpoint_key(proxy)):
            if extra not in keys:
                keys.append(extra)
        now = time.time()

        # The cooldown belongs to the exit that failed, not to the gateway it
        # shares: an aggregate row still carries the counters (a brand-new
        # session on a known-bad endpoint inherits the record and is ranked
        # down by rate) but only the exact session row arms the cooldown, so
        # one 403-storm on one sticky session no longer freezes its siblings.
        exact_key = self.key(proxy)

        def mutate(data: dict[str, Any]) -> None:
            for item_key in keys:
                row = data.setdefault(
                    item_key,
                    {"success": 0, "failure": 0, "cooldown_until": 0, "last_error": "", "updated_at": now},
                )
                _record_row(row, ok=ok, error=error, now=now, allow_cooldown=item_key == exact_key)
            self._prune_stale(data, now)

        with _FILE_LOCK:
            update_state_file(self._path, mutate, compact=True)

    def cooldown_remaining(self, proxy: str) -> float:
        """Seconds this exit is still cooling across all three of its row keys."""
        if not str(proxy or "").strip():
            return 0.0
        keys = (self.key(proxy), self.template_key(proxy), self._endpoint_key(proxy))
        data = self._read()
        until = 0.0
        for key in keys:
            row = data.get(key)
            if isinstance(row, Mapping):
                until = max(until, float(row.get("cooldown_until") or 0))
        return max(0.0, until - time.time())

    def rank(self, proxies: list[str]) -> list[str]:
        """Order candidates worst-last: cooling, then worst success rate, then most failed.

        P2-4: the success rate is additively smoothed (Laplace, prior=1) instead of
        the raw ``success / (success + failure)``. The raw ratio had two defects:

        * a proxy with **one** lucky success scored 1.0 and outranked a proven
          8-of-10 endpoint at 0.8, so a single fluke could pin traffic to an
          untested endpoint;
        * every never-used proxy collapsed onto 0.0, identical to a proxy with
          zero successes and zero *recorded* failures -- so cold start silently
          degenerated to config order and a newly added endpoint could only win
          once an incumbent had already failed.

        Smoothing puts an unproven proxy at a neutral 0.5: behind proven-good
        endpoints, ahead of ones carrying a failure record. It therefore gets its
        turn without random churn, and low-sample endpoints can no longer spike
        to the top. Ties (including all-fresh pools) still fall back to config
        order, because :func:`sorted` is stable.
        """
        if not proxies:
            return []
        now = time.time()
        if (
            _NATIVE_RANK_PROXIES is not None
            and type(self)._read is ProxyHealthTracker._read
            and "_read" not in self.__dict__
            and all(isinstance(p, str) for p in proxies)
            # The native fast path predates exact sticky-session cooldowns.
            # Keep it for static endpoints, but use the Python scorer whenever
            # a candidate carries session identity so per-session cooldowns are
            # honored consistently.
            and all(self.key(p) == self.template_key(p) for p in proxies)
        ):
            with _FILE_LOCK, self._lock:
                try:
                    raw_json = self._path.read_text(encoding="utf-8")
                except OSError:
                    raw_json = "{}"
            return list(_rank_proxies_from_json(raw_json, proxies, now))

        with _FILE_LOCK, self._lock:
            data = self._read()
        return _rank_proxies_from_data(data, proxies, now)


def cooldown_seconds_for(error: str, fail_streak: int) -> float:
    """Cooldown for one failure: tier base, doubled per consecutive failure.

    ``fail_streak`` is the row's consecutive-failure count including this one;
    the streak is what makes recovery a half-open probe: the row re-enters the
    pool when the cooldown expires, one success resets it, and another failure
    waits twice as long.
    """
    text = str(error or "").lower()
    base = _COOLDOWN_DEFAULT_SECONDS
    for needles, seconds in _COOLDOWN_TIERS:
        if any(needle in text for needle in needles):
            base = seconds
            break
    exponent = max(0, min(int(fail_streak) - 3, 6))
    return min(base * 2**exponent, _COOLDOWN_MAX_SECONDS)


def _record_row(row: dict[str, Any], *, ok: bool, error: str, now: float, allow_cooldown: bool = True) -> None:
    """Fold one outcome into one health row (decay, counters, tiered cooldown).

    ``allow_cooldown=False`` updates the counters only: that is what the
    aggregate gateway/template rows get when the proxy carries a session
    identity, so the cooldown stays on the exit that actually failed.
    """
    last_ts = float(row.get("updated_at") or 0)
    if last_ts > 0 and (now - last_ts) >= _DECAY_WINDOW_SECONDS:
        row["success"] = int(row.get("success", 0) or 0) // 2
        row["failure"] = int(row.get("failure", 0) or 0) // 2
    field = "success" if ok else "failure"
    row[field] = int(row.get(field, 0) or 0) + 1
    row["last_error"] = "" if ok else str(error or "")[:120]
    row["updated_at"] = now
    failure = int(row.get("failure", 0) or 0)
    if ok:
        row["cooldown_until"] = 0
        row["fail_streak"] = 0
        return
    streak = int(row.get("fail_streak", 0) or 0) + 1
    row["fail_streak"] = streak
    if allow_cooldown and failure >= 3 and failure > int(row.get("success", 0) or 0):
        row["cooldown_until"] = now + cooldown_seconds_for(error, streak)


def _rank_proxies_from_data(data: Mapping[str, Any], proxies: list[str], now: float) -> list[str]:
    def score(proxy: str) -> tuple[int, float, int]:
        # Prefer aggregate counters for stable ranking, but inspect all three
        # identities for cooldown.  The exact sticky-session row is the one
        # that prevents a failed session from being selected behind a healthy
        # sibling on the same gateway.
        exact = data.get(ProxyHealthTracker.key(proxy), {})
        template = data.get(ProxyHealthTracker.template_key(proxy), {})
        endpoint = data.get(ProxyHealthTracker._endpoint_key(proxy), {})
        # Only a non-empty mapping represents an actual recorded row. Using
        # ``isinstance(candidate, Mapping)`` alone treated a missing key's ``{}``
        # default as an existing clean record and masked the endpoint stats.
        rows = [row for row in (exact, template, endpoint) if isinstance(row, Mapping) and row]
        row = next(
            (candidate for candidate in (exact, template, endpoint) if isinstance(candidate, Mapping) and candidate), {}
        )
        cooldown = max((float(candidate.get("cooldown_until", 0) or 0) for candidate in rows), default=0.0)
        if cooldown > now:
            return (1, cooldown, 0)
        success = int(row.get("success", 0) or 0)
        failure = int(row.get("failure", 0) or 0)
        last_ts = float(row.get("updated_at") or 0)
        if last_ts > 0 and (now - last_ts) >= _DECAY_WINDOW_SECONDS:
            success //= 2
            failure //= 2
        rate = (success + _SMOOTHING_PRIOR) / (success + failure + 2 * _SMOOTHING_PRIOR)
        return (0, -rate, failure)

    return sorted(dict.fromkeys(proxies), key=score)


def _rank_proxies_from_json(health_json: str, proxies: list[str], now: float) -> list[str]:
    """Pure batch entry point backed by ``sms_kernel_rs.proxy_health_rank``."""
    if _NATIVE_RANK_PROXIES is not None and isinstance(health_json, str) and all(isinstance(p, str) for p in proxies):
        return list(_NATIVE_RANK_PROXIES(health_json, proxies, float(now)))
    try:
        parsed = json.loads(health_json)
        data: Mapping[str, Any] = parsed if isinstance(parsed, dict) else {}
    except (ValueError, TypeError):
        data = {}
    return _rank_proxies_from_data(data, proxies, now)


def proxy_health_key(proxy: str) -> str:
    return ProxyHealthTracker.key(proxy)


def proxy_health_template_key(proxy: str) -> str:
    return ProxyHealthTracker.template_key(proxy)


def rank_proxies(health_json: str, proxies: list[str], now: float) -> list[str]:
    return _rank_proxies_from_json(health_json, proxies, now)


__all__ = [
    "ProxyHealthTracker",
    "cooldown_seconds_for",
    "proxy_health_key",
    "proxy_health_template_key",
    "rank_proxies",
]
