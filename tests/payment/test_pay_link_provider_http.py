"""D12: both pay_link provider clients share one pooled-session owner."""

from __future__ import annotations

import threading

from sms_tool.pay_link import _provider_http, extract_server, seashore


def test_extract_server_and_seashore_reuse_one_session_per_thread():
    extract_a = extract_server._pooled_http_session()
    extract_b = extract_server._pooled_http_session()
    seashore_a = seashore._http_session()
    seashore_b = seashore._http_session()

    assert extract_a is extract_b
    assert seashore_a is seashore_b
    # Separate thread-local slots: one provider's session must not leak to the other.
    assert extract_a is not seashore_a

    other: list[object] = []

    def _worker() -> None:
        other.append(extract_server._pooled_http_session())
        other.append(seashore._http_session())

    thread = threading.Thread(target=_worker)
    thread.start()
    thread.join(timeout=5)

    assert len(other) == 2
    assert other[0] is not extract_a
    assert other[1] is not seashore_a


def test_pooled_session_mounts_http_and_https_adapters():
    store = threading.local()
    session = _provider_http.pooled_session(store, pool_connections=2, pool_maxsize=4)

    assert _provider_http.pooled_session(store, pool_connections=2, pool_maxsize=4) is session
    assert "https://" in session.adapters
    assert "http://" in session.adapters
    adapter = session.adapters["https://"]
    assert getattr(adapter, "_pool_connections", None) == 2
    assert getattr(adapter, "_pool_maxsize", None) == 4


def test_provider_http_is_the_only_owner_of_http_adapter():
    for module in (extract_server, seashore):
        source = __import__(module.__name__, fromlist=["x"]).__dict__
        assert "HTTPAdapter" not in source
