"""Behaviour tests for the promotion batch's whole-batch egress guards.

Three guards, added after the 2026-09-29 incident where a wholly dead proxy
pool turned a 15-account run into ~95 silent minutes:

1. **Preflight** -- one probe per sampled candidate before any account is
   touched. A pool where every candidate is a transport failure aborts the batch
   in seconds instead of walking every account through every candidate.
2. **Circuit breaker** -- N consecutive *transport* failures trip the batch and
   the remaining accounts are parked. A per-account verdict (401 / an HTTP
   reply) proves the environment is alive and must not trip it.
3. **Per-candidate progress** -- a ``proxy_attempt`` event per candidate, so the
   UI shows rotation instead of freezing until the account ends.

``tests/conftest.py::_no_real_promotion_preflight`` neutralises the preflight's
network by default; these tests re-patch ``promotion_batch.probe_openai_edge``
in the body (their monkeypatch runs after the fixture, so it wins).
"""

from __future__ import annotations

import json

import pytest

from sms_tool.accounts import promotion_batch
from sms_tool.proxy.edge_probe import BLOCKED, CLEAN, DEAD, EdgeVerdict


def _verdict(status: str) -> EdgeVerdict:
    return EdgeVerdict(proxy="***:***", status=status)


def _transport_failure(_account, **_kwargs):
    return {
        "ok": False,
        "promotion_status": "检测失败",
        "error": "Failed to perform, curl: (28) Connection timed out",
    }


@pytest.fixture
def one_account(monkeypatch):
    monkeypatch.setattr(promotion_batch, "CFG", {})
    monkeypatch.setattr(
        "sms_tool.storage.get_account_record",
        lambda email: {
            "email": email,
            "access_token": "at",
            "raw_json": json.dumps({"access_token": "at"}),
        },
    )
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)


@pytest.fixture
def five_accounts(monkeypatch):
    emails = [f"a{index}@example.com" for index in range(5)]
    monkeypatch.setattr(promotion_batch, "CFG", {})
    monkeypatch.setattr(
        "sms_tool.storage.get_account_record",
        lambda email: {
            "email": email,
            "access_token": "at",
            "raw_json": json.dumps({"access_token": "at"}),
        },
    )
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)
    return emails


def _events(monkeypatch) -> list[tuple[tuple, dict]]:
    captured: list[tuple[tuple, dict]] = []
    monkeypatch.setattr(
        promotion_batch, "_emit_account_batch_event", lambda *args, **kwargs: captured.append((args, kwargs))
    )
    return captured


# --------------------------------------------------------------------------
# Guard 1: preflight
# --------------------------------------------------------------------------


def test_all_dead_pool_aborts_before_any_account(monkeypatch, one_account):
    probed: list[str] = []
    monkeypatch.setattr(promotion_batch, "probe_openai_edge", lambda proxy, **kwargs: _verdict(DEAD))
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: probed.append(account["email"]) or {"ok": True},
    )
    events = _events(monkeypatch)

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1, proxy="http://dead.example:8080")

    assert result["ok"] is False
    assert result["error_code"] == "egress_pool_unavailable"
    assert result["results"] == []
    assert result["requested"] == 1
    assert probed == [], "no account may be probed once the pool is known dead"
    assert any(args[1] == "batch_aborted" for args, _ in events)


def test_blocked_edge_is_still_usable_and_the_batch_proceeds(monkeypatch, one_account):
    """A Cloudflare 403 at the login edge proves the proxy carried the request."""
    monkeypatch.setattr(promotion_batch, "probe_openai_edge", lambda proxy, **kwargs: _verdict(BLOCKED))
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {"ok": True, "promotion_status": "Free·无优惠"},
    )

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1, proxy="http://edge.example:8080")

    assert result["success"] == 1
    assert "error_code" not in result


def test_direct_egress_never_probes(monkeypatch, one_account):
    def _boom(*args, **kwargs):
        raise AssertionError("preflight must not probe when there is no proxy pool")

    monkeypatch.setattr(promotion_batch, "probe_openai_edge", _boom)
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {"ok": True, "promotion_status": "Free·无优惠"},
    )

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1)

    assert result["success"] == 1


def test_preflight_budget_fits_residential_latency():
    """2026-12-16: a healthy Oxylabs JP pool answered in 4.2-5.6s with >6s tails.

    The 6s / 3-sample budget classified it as dead and aborted a 100-account
    batch before any account was probed.
    """
    assert promotion_batch.PROMOTION_PREFLIGHT_SAMPLE >= 5
    assert promotion_batch.PROMOTION_PREFLIGHT_TIMEOUT_SECONDS >= 12.0


def test_preflight_samples_five_candidates_concurrently_and_stops_at_the_sample_cap(monkeypatch, one_account):
    import threading

    barrier = threading.Barrier(5, timeout=5)
    lock = threading.Lock()
    seen: list[str] = []

    def probe(proxy, **kwargs):
        with lock:
            seen.append(proxy)
        # Serial probing would trip the barrier here instead of reaching five
        # bodies; the pool is dead, so only the concurrency is under test.
        barrier.wait()
        return _verdict(DEAD)

    monkeypatch.setattr(promotion_batch, "probe_openai_edge", probe)
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {"ok": True, "promotion_status": "Free·无优惠"},
    )
    pool = "\n".join(f"http://dead{i}.example:1" for i in range(1, 8))

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1, proxy_pool=pool)

    assert result["error_code"] == "egress_pool_unavailable"
    # Even sampling over 7 candidates takes both ends (dead1 .. dead7), not just the head.
    assert sorted(seen) == [
        "http://dead1.example:1",
        "http://dead3.example:1",
        "http://dead4.example:1",
        "http://dead5.example:1",
        "http://dead7.example:1",
    ]


def test_preflight_samples_evenly_across_the_whole_pool(monkeypatch, one_account):
    """Regression 2026-12-28: sample 5 of a 10-entry pool only ever probed the head.

    The pool's first entries went over the 12s probe timeout while the tail was
    healthy, so the batch aborted; the second click worked. Even sampling must
    reach beyond the head so a healthy tail can save the preflight.
    """
    seen: list[str] = []

    def probe(proxy, **kwargs):
        seen.append(proxy)
        return _verdict(CLEAN if "live" in proxy else DEAD)

    monkeypatch.setattr(promotion_batch, "probe_openai_edge", probe)
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {"ok": True, "promotion_status": "Free·无优惠"},
    )
    pool = "\n".join(
        [*(f"http://head{i}.example:1" for i in range(1, 6)), *(f"http://live{i}.example:1" for i in range(1, 6))]
    )

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1, proxy_pool=pool)

    assert result["success"] == 1
    assert "error_code" not in result
    assert any("live" in proxy for proxy in seen), "the tail of the pool must be sampled too"


def test_preflight_accepts_a_pool_when_only_a_later_sample_answers(monkeypatch, one_account):
    """Regression 2026-12-16: the first three sessions timed out while later ones were healthy."""

    def probe(proxy, **kwargs):
        return _verdict(CLEAN if "live" in proxy else DEAD)

    monkeypatch.setattr(promotion_batch, "probe_openai_edge", probe)
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {"ok": True, "promotion_status": "Free·无优惠"},
    )
    pool = "\n".join(
        ["http://dead1.example:1", "http://dead2.example:1", "http://dead3.example:1", "http://live.example:1"]
    )

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1, proxy_pool=pool)

    assert result["success"] == 1
    assert "error_code" not in result


# --------------------------------------------------------------------------
# Guard 2: circuit breaker
# --------------------------------------------------------------------------


def test_consecutive_transport_failures_trip_and_park_the_rest(monkeypatch, five_accounts):
    monkeypatch.setattr(promotion_batch, "check_account_promotion", _transport_failure)

    result = promotion_batch.refresh_promotion_statuses(five_accounts, workers=1, proxy="http://only.example:8080")

    assert result["circuit_breaker_tripped"] is True
    parked = [item for item in result["results"] if item.get("skipped")]
    assert len(parked) == 2, "threshold 3 leaves 2 of 5 accounts parked"
    assert all(item["promotion_status"] == "批次已熔断" for item in parked)
    assert result["transport_failed"] == 3


def test_unauthorized_failures_never_trip_the_breaker(monkeypatch, five_accounts):
    """A dead access token is a per-account verdict, not a dead environment."""
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {
            "ok": False,
            "promotion_status": "AT失效",
            "error": "token_invalid",
            "status_code": 401,
        },
    )

    result = promotion_batch.refresh_promotion_statuses(five_accounts, workers=1, proxy="http://only.example:8080")

    assert result["circuit_breaker_tripped"] is False
    assert result["unauthorized"] == 5
    assert not any(item.get("skipped") for item in result["results"])


def test_http_reply_failures_never_trip_the_breaker(monkeypatch, five_accounts):
    """An HTTP answer means the tunnel works, so the consecutive count resets."""
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {
            "ok": False,
            "promotion_status": "HTTP 403",
            "error": "http_403",
            "status_code": 403,
        },
    )

    result = promotion_batch.refresh_promotion_statuses(five_accounts, workers=1, proxy="http://only.example:8080")

    assert result["circuit_breaker_tripped"] is False
    assert not any(item.get("skipped") for item in result["results"])


def test_a_success_resets_the_consecutive_count(monkeypatch, five_accounts):
    """Two transport failures then a success must not leave the breaker primed."""
    outcomes = iter(
        [
            _transport_failure(None),
            _transport_failure(None),
            {"ok": True, "promotion_status": "Free·无优惠"},
            _transport_failure(None),
            _transport_failure(None),
        ]
    )
    monkeypatch.setattr(promotion_batch, "check_account_promotion", lambda account, **kwargs: next(outcomes))

    result = promotion_batch.refresh_promotion_statuses(five_accounts, workers=1, proxy="http://only.example:8080")

    assert result["circuit_breaker_tripped"] is False
    assert result["success"] == 1


def test_breaker_threshold_is_configurable(monkeypatch, five_accounts):
    monkeypatch.setattr(promotion_batch, "CFG", {"registration": {"batch_circuit_breaker_threshold": 2}})
    monkeypatch.setattr(promotion_batch, "check_account_promotion", _transport_failure)

    result = promotion_batch.refresh_promotion_statuses(five_accounts, workers=1, proxy="http://only.example:8080")

    assert result["circuit_breaker_tripped"] is True
    assert sum(1 for item in result["results"] if item.get("skipped")) == 3


def test_breaker_can_be_disabled(monkeypatch, five_accounts):
    monkeypatch.setattr(promotion_batch, "CFG", {"registration": {"batch_circuit_breaker_enabled": False}})
    monkeypatch.setattr(promotion_batch, "check_account_promotion", _transport_failure)

    result = promotion_batch.refresh_promotion_statuses(five_accounts, workers=1, proxy="http://only.example:8080")

    assert result["circuit_breaker_tripped"] is False
    assert not any(item.get("skipped") for item in result["results"])


def test_parked_accounts_are_not_counted_as_persist_failures(monkeypatch, five_accounts):
    monkeypatch.setattr(promotion_batch, "check_account_promotion", _transport_failure)

    result = promotion_batch.refresh_promotion_statuses(five_accounts, workers=1, proxy="http://only.example:8080")

    assert result["persist_failed"] == 0, "a parked account never attempted a save"


# --------------------------------------------------------------------------
# Guard 3: per-candidate progress
# --------------------------------------------------------------------------


def test_each_candidate_emits_a_progress_event(monkeypatch, one_account):
    monkeypatch.setattr(promotion_batch, "check_account_promotion", _transport_failure)
    events = _events(monkeypatch)

    promotion_batch.refresh_promotion_statuses(
        ["a@example.com"],
        workers=1,
        proxy_pool="http://a.example:1\nhttp://b.example:1\nhttp://c.example:1",
    )

    details = [kwargs["detail"] for args, kwargs in events if args[1] == "proxy_attempt"]
    assert details == ["代理 1/3", "代理 2/3", "代理 3/3"]
    assert all(kwargs["total"] == 1 for args, kwargs in events if args[1] == "proxy_attempt")


# --------------------------------------------------------------------------
# Browser-context degradation
# --------------------------------------------------------------------------


def test_missing_browser_context_degrades_to_protocol_instead_of_failing(monkeypatch):
    """A browser-registered account must still be probed when its browser is gone.

    The batch used to answer ``browser_context_unavailable`` for every such
    account. That is an *environment* error reported as a per-account verdict:
    a machine without Playwright/Camoucat marked every browser-registered
    account 检测失败. The probe now runs over the protocol transport (same AT,
    same saved fingerprint via ``bind_account_identity``) and records the
    degradation, matching what the liveness batch already does.
    """
    from contextlib import nullcontext

    identity = {"browser_identity": {"driver": "camoucat"}}
    monkeypatch.setattr(promotion_batch, "CFG", {})
    monkeypatch.setattr(
        "sms_tool.storage.get_account_record",
        lambda email: {
            "email": email,
            "access_token": "at",
            "raw_json": json.dumps({"access_token": "at", "identity_context": identity}),
        },
    )
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)
    monkeypatch.setattr(promotion_batch, "browser_fetch_for_account", lambda *a, **k: nullcontext(None))
    seen = []

    def fake_probe(account, **kwargs):
        seen.append(kwargs.get("browser_fetch"))
        return {"ok": True, "promotion_status": "Free·无优惠"}

    monkeypatch.setattr(promotion_batch, "check_account_promotion", fake_probe)

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1, proxy="http://edge.example:8080")

    assert result["success"] == 1, "an unavailable browser must not fail the account"
    assert seen == [None], "the probe falls back to the protocol transport"
    assert result["results"][0]["probe"]["browser_fallback"] == "unavailable"


def test_available_browser_context_is_still_used(monkeypatch):
    """The fallback must not replace the browser path when it works."""
    from contextlib import nullcontext

    identity = {"browser_identity": {"driver": "camoucat"}}
    monkeypatch.setattr(promotion_batch, "CFG", {})
    monkeypatch.setattr(
        "sms_tool.storage.get_account_record",
        lambda email: {
            "email": email,
            "access_token": "at",
            "raw_json": json.dumps({"access_token": "at", "identity_context": identity}),
        },
    )
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)
    sentinel_fetch = lambda *a, **k: {"status_code": 200, "body": {}}  # noqa: E731
    monkeypatch.setattr(promotion_batch, "browser_fetch_for_account", lambda *a, **k: nullcontext(sentinel_fetch))
    seen = []

    def fake_probe(account, **kwargs):
        seen.append(kwargs.get("browser_fetch"))
        return {"ok": True, "promotion_status": "Free·无优惠"}

    monkeypatch.setattr(promotion_batch, "check_account_promotion", fake_probe)

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1, proxy="http://edge.example:8080")

    assert result["success"] == 1
    assert seen == [sentinel_fetch]
    assert "browser_fallback" not in result["results"][0]["probe"]


# --------------------------------------------------------------------------
# Failure-class mapping
# --------------------------------------------------------------------------


def test_transport_is_the_only_environment_failure_class():
    assert (
        promotion_batch._promotion_env_failure_class(
            {"ok": False, "probe": {"ok": False, "error": "curl: (28) timed out"}}
        )
        == "network"
    )
    assert (
        promotion_batch._promotion_env_failure_class({"ok": False, "probe": {"ok": False, "status_code": 401}})
        == "account"
    )
    assert (
        promotion_batch._promotion_env_failure_class({"ok": False, "probe": {"ok": False, "status_code": 403}})
        == "account"
    )
