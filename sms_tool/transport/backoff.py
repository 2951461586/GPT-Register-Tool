"""Transport-level backoff and cooldown clamping.

Deliberately dependency-free (stdlib only). Both the HTTP transport layer and
the registration policy layer need these two helpers, and the transport layer
must not import policy -- that back edge is exactly why this module exists.

Nothing here knows what a "registration" is. If a helper starts needing
registration vocabulary, it belongs in ``registration_policy`` instead.
The HTTP 429 cooldown state below is transport state shared by both the
protocol workflow and ``auth_flow`` (which cannot import the registration
concurrency module without a cycle).
"""

import hashlib
import threading
import time

_rate_limit_lock = threading.Lock()
#: Process-wide circuit (armed by an egress-less 429, or promoted when enough
#: distinct exits are throttled at once). Included in every admission check.
_rate_limit_blocked_until = 0.0
#: Per-exit deadlines. A 429 is an exit verdict, not a batch verdict: one
#: throttled residential exit used to pause every other exit's workers.
_egress_blocked_until: dict[str, float] = {}
#: Distinct exits throttled at once that promote the pause to the shared circuit
#: (many independent exits refusing us is the shared-edge case the global state
#: was built for).
GLOBAL_PROMOTION_EGRESSES = 3


def egress_key(proxy: object) -> str:
    """Credential-free key identifying one configured exit.

    Delegates session-token stripping to :mod:`sms_tool.proxy.entry` (the single
    parsing owner) and hashes the result so no credential ever sits in a dict
    key. Imported late: ``transport`` is layer 5 and ``proxy`` is a sibling
    package whose module-level edge count is frozen.
    """
    text = str(proxy or "").strip()
    if not text:
        return ""
    try:
        from ..proxy.entry import strip_session_id
    except ImportError:  # pragma: no cover - a broken install still gets a key
        return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16]
    stripped = strip_session_id(text) or text
    return hashlib.sha256(stripped.encode("utf-8", "ignore")).hexdigest()[:16]


def mark_rate_limited(retry_after_seconds: float = 300.0, egress: str = "") -> float:
    """Pause upstream admissions after a 429, scoped to ``egress`` when known."""
    global _rate_limit_blocked_until
    delay = bounded_cooldown(retry_after_seconds or 300.0)
    deadline = time.time() + delay
    key = str(egress or "").strip()
    with _rate_limit_lock:
        if not key:
            _rate_limit_blocked_until = max(_rate_limit_blocked_until, deadline)
            return _rate_limit_blocked_until
        _egress_blocked_until[key] = max(_egress_blocked_until.get(key, 0.0), deadline)
        now = time.time()
        active = sum(1 for value in _egress_blocked_until.values() if value > now)
        if active >= GLOBAL_PROMOTION_EGRESSES:
            _rate_limit_blocked_until = max(_rate_limit_blocked_until, deadline)
        return _egress_blocked_until[key]


def clear_rate_limit(egress: str | None = None) -> None:
    """Clear everything, or (with ``egress``) only that exit's pause."""
    global _rate_limit_blocked_until
    with _rate_limit_lock:
        key = str(egress or "").strip() if egress is not None else None
        if key is None:
            _rate_limit_blocked_until = 0.0
            _egress_blocked_until.clear()
        elif key:
            _egress_blocked_until.pop(key, None)
        else:
            _rate_limit_blocked_until = 0.0


def rate_limit_remaining(egress: str = "") -> float:
    """Seconds until admissions resume for ``egress`` (empty = shared circuit)."""
    with _rate_limit_lock:
        now = time.time()
        best = _rate_limit_blocked_until
        key = str(egress or "").strip()
        if key:
            best = max(best, _egress_blocked_until.get(key, 0.0))
        for stale in [name for name, value in _egress_blocked_until.items() if value <= now]:
            _egress_blocked_until.pop(stale, None)
        return max(0.0, best - now)


def transport_backoff(attempt: int, base_delay: float) -> float:
    """Exponential backoff for transport retries: ``base_delay * 2^(attempt-1)``.

    Capped at 15s so a misconfigured ``retry_delay`` cannot stall a batch.
    """
    return min(max(0.0, base_delay) * 2 ** max(0, min(attempt - 1, 10)), 15.0)


def bounded_cooldown(seconds: float, default: float = 300.0) -> float:
    """Clamp a Retry-After style cooldown into ``[1.0, 3600.0]``.

    ``seconds is None`` falls back to ``default``; the lower bound of 1.0 keeps
    a hostile ``Retry-After: 0`` from turning into a hot retry loop.
    """
    return max(1.0, min(float(default if seconds is None else seconds), 3600.0))
