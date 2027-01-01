"""A recorded account keeps its transport stack.

``select_backend`` samples the ``wreq`` canary by device seed, so a run is
deterministic -- but only while the canary setting itself is unchanged. These
tests pin the recorded stack: the backend used at registration is stored on the
account identity and re-bound on every worker entry, so a relogin or probe can
never flip the same account from ``curl_cffi`` to ``wreq`` (a different
ClientHello) or back.
"""

from __future__ import annotations

from sms_tool.accounts.account_identity import (
    account_identity,
    bind_account_identity,
    create_registration_identity,
)
from sms_tool.transport import http_backend


def _clear_bind():
    http_backend.bind_protocol_backend("")


def test_a_bound_backend_wins_over_configuration_and_canary(monkeypatch):
    _clear_bind()
    try:
        monkeypatch.setattr(http_backend, "configured_backend", lambda: "wreq")
        http_backend.bind_protocol_backend("curl_cffi")

        assert http_backend.select_backend(canary_seed="seed") == ("curl_cffi", "pinned")
    finally:
        _clear_bind()


def test_binding_an_account_without_a_record_clears_the_previous_thread_state():
    _clear_bind()
    try:
        http_backend.bind_protocol_backend("wreq")
        identity = create_registration_identity("http://u:p@gateway:8000", fingerprint_key="firefox144")
        bind_account_identity(identity)

        assert identity["protocol_backend"] == ""
        assert http_backend.bound_protocol_backend() == ""
    finally:
        _clear_bind()


def test_the_recorded_backend_round_trips_through_the_identity():
    _clear_bind()
    try:
        identity = create_registration_identity(
            "http://u:p@gateway:8000",
            fingerprint_key="firefox144",
            protocol_backend="wreq",
        )
        restored = account_identity({"identity_context": identity})
        bind_account_identity(restored)

        assert http_backend.bound_protocol_backend() == "wreq"
        assert http_backend.select_backend() == ("wreq", "pinned")
    finally:
        _clear_bind()


def test_an_unknown_backend_string_is_ignored_not_bound():
    _clear_bind()
    try:
        assert http_backend.bind_protocol_backend("curl") == ""
        assert http_backend.bound_protocol_backend() == ""
    finally:
        _clear_bind()
