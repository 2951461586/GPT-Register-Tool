"""Shared per-thread pooled ``requests.Session`` for third-party pay_link providers.

Extract-server (CDK) and Seashore are third-party services **outside** Cloudflare,
so they intentionally use plain ``requests``/system TLS (unlike the protocol lanes
that go through ``payment.wire``/``curl_cffi`` and the browser-fingerprint stack).
This module is the single owner of the bounded per-thread connection pool those
providers share; each provider keeps its own ``threading.local`` slot so tests
can patch one provider's session without affecting the other.
"""

from __future__ import annotations

import threading

import requests
from requests.adapters import HTTPAdapter


def pooled_session(store: threading.local, *, pool_connections: int, pool_maxsize: int) -> requests.Session:
    """Return the calling thread's pooled session for ``store``, creating it once."""
    session = getattr(store, "session", None)
    if isinstance(session, requests.Session):
        return session
    created = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_connections, pool_maxsize=pool_maxsize)
    created.mount("https://", adapter)
    created.mount("http://", adapter)
    store.session = created
    return created


__all__ = ["pooled_session"]
