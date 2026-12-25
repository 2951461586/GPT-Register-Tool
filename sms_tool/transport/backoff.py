"""Transport-level backoff and cooldown clamping.

Deliberately dependency-free (stdlib only). Both the HTTP transport layer and
the registration policy layer need these two helpers, and the transport layer
must not import policy -- that back edge is exactly why this module exists.

Nothing here knows what a "registration" is. If a helper starts needing
registration vocabulary, it belongs in ``registration_policy`` instead.
The HTTP 429 cooldown state below is process-wide transport state shared by
both the protocol workflow and ``auth_flow`` (which cannot import the
registration concurrency module without a cycle).
"""

import threading
import time

_rate_limit_lock = threading.Lock()
_rate_limit_blocked_until = 0.0


def mark_rate_limited(retry_after_seconds: float = 300.0) -> float:
    """Pause new upstream admissions after an HTTP 429 on a shared egress."""
    global _rate_limit_blocked_until
    delay = bounded_cooldown(retry_after_seconds or 300.0)
    with _rate_limit_lock:
        _rate_limit_blocked_until = max(_rate_limit_blocked_until, time.time() + delay)
        return _rate_limit_blocked_until


def clear_rate_limit() -> None:
    global _rate_limit_blocked_until
    with _rate_limit_lock:
        _rate_limit_blocked_until = 0.0


def rate_limit_remaining() -> float:
    with _rate_limit_lock:
        return max(0.0, _rate_limit_blocked_until - time.time())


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
