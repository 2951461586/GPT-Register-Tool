"""Offline tests for Browser302 flow optimization bundle (P1-1/P1-2/P2-1/P2-2/P3)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sms_tool.accounts import account_liveness
from sms_tool.browser import fingerprint_pool
from sms_tool.registration_drivers.browser_flow import flow_steps, orchestrator


def test_promotion_browser_fetch_skips_cloud_container_for_remote_driver():
    browser = MagicMock()
    with patch.object(
        account_liveness, "account_identity", return_value={"browser_identity": {"driver": "browser302"}}
    ):
        with patch("sms_tool.registration_drivers.external_sessions.create_browser_session") as create_mock:
            with account_liveness.browser_fetch_for_account({"email": "a@example.com"}, proxy=None) as fn:
                assert fn is None
            create_mock.assert_not_called()


def test_goto_tunnel_failure_does_not_retry_in_place():
    page = MagicMock()
    page.goto.side_effect = RuntimeError(
        "Page.goto: net::ERR_TUNNEL_CONNECTION_FAILED at https://chatgpt.com/auth/login"
    )
    with pytest.raises(RuntimeError, match="ERR_TUNNEL_CONNECTION_FAILED"):
        orchestrator._goto_with_retry(page, "https://chatgpt.com/auth/login", timeout_ms=30000, attempts=2)
    assert page.goto.call_count == 1  # tunnel failure must not retry wait_until


def test_goto_net_timed_out_does_not_retry_in_place():
    page = MagicMock()
    page.goto.side_effect = RuntimeError(
        'Page.goto: net::ERR_TIMED_OUT at https://chatgpt.com/auth/login\nCall log:\n  - navigating, waiting until "commit"'
    )
    with pytest.raises(RuntimeError, match="ERR_TIMED_OUT"):
        orchestrator._goto_with_retry(page, "https://chatgpt.com/auth/login", timeout_ms=30000, attempts=2)
    assert page.goto.call_count == 1


def test_goto_connection_timed_out_does_not_retry_in_place():
    page = MagicMock()
    page.goto.side_effect = RuntimeError("Page.goto: net::ERR_CONNECTION_TIMED_OUT at https://chatgpt.com/auth/login")
    with pytest.raises(RuntimeError, match="ERR_CONNECTION_TIMED_OUT"):
        orchestrator._goto_with_retry(page, "https://chatgpt.com/auth/login", timeout_ms=30000, attempts=2)
    assert page.goto.call_count == 1


def test_goto_non_tunnel_transient_still_retries():
    page = MagicMock()
    page.goto.side_effect = [RuntimeError("navigation aborted timeout"), 1]
    assert orchestrator._goto_with_retry(page, "https://chatgpt.com/auth/login", timeout_ms=30000, attempts=2) == 2
    assert page.goto.call_count == 2


def test_gateway_geo_memo_reuses_result_across_sticky_session_ids():
    fingerprint_pool._GATEWAY_GEO_CACHE.clear()
    fake_geo = MagicMock()
    fake_geo.known = True
    fake_geo.to_dict.return_value = {"country": "IN", "timezone": "Asia/Kolkata"}
    resolver = MagicMock()
    resolver.resolve.return_value = fake_geo

    p1 = "http://user-session-AAAA1111:pw@proxy.example.com:2222"
    p2 = "http://user-session-BBBB2222:pw@proxy.example.com:2222"
    with patch.object(fingerprint_pool._geo, "shared_geo_resolver", return_value=resolver):
        r1 = fingerprint_pool.detect_proxy_exit_geo(p1, enabled=True)
        r2 = fingerprint_pool.detect_proxy_exit_geo(p2, enabled=True)

    assert r1 == r2 == {"country": "IN", "timezone": "Asia/Kolkata"}
    assert resolver.resolve.call_count == 1  # second sticky session hit gateway memo
    # Real upstream proxy string (with credentials) was passed to the probe resolver, not stripped token.
    probed_arg = resolver.resolve.call_args_list[0].args[0]
    assert "session-AAAA1111" in probed_arg
    fingerprint_pool._GATEWAY_GEO_CACHE.clear()


def test_remote_browser_session_scope_bypasses_local_process_pool():
    @contextmanager
    def fake_session_scope(**_kwargs: Any):
        s = MagicMock()
        with s as entered:
            yield entered

    factory = MagicMock()
    session_obj = MagicMock()
    factory.return_value = session_obj
    session_obj.__enter__ = MagicMock(return_value=session_obj)
    session_obj.__exit__ = MagicMock(return_value=False)

    config = {"registration": {"browser_process_pool": {"enabled": True}}}
    with patch("sms_tool.browser.pool.BrowserProcessPool") as pool_cls:
        with flow_steps._browser_session_scope(
            driver_name="browser302",
            config=config,
            proxy=None,
            headless=True,
            timeout_ms=60000,
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            browser_identity=None,
            viewport=None,
            session_factory=factory,
        ) as yielded:
            assert yielded is session_obj
        pool_cls.assert_not_called()
    factory.assert_called_once()


def test_geo_audit_fingerprint_country_populated_for_remote_browser():
    with (
        patch.object(fingerprint_pool, "detect_proxy_exit_geo", return_value={}),
        patch.object(fingerprint_pool, "select_browser_profile", return_value={"navigator_language": "en-IN"}),
        patch(
            "sms_tool.registration_drivers.browser_flow.decisions.aligned_locale_timezone",
            return_value=("en-IN", "Asia/Kolkata"),
        ),
    ):
        _, _, _, _, geo_audit, _ = orchestrator._resolve_browser_geo_and_profile(
            driver_name="browser302",
            proxy=None,
            proxy_metadata=None,
            device_id="dev-1",
            locale="en-IN",
            timezone_id="Asia/Kolkata",
            browser_geo_enabled=False,
            config={},
        )
    assert geo_audit["fingerprint_country"] == "IN"


def test_finalize_browser_registration_has_length_headroom():
    import ast
    from pathlib import Path

    from sms_tool.registration_drivers.browser_flow import result_assembly

    # The body moved out of orchestrator.py into result_assembly.py (2026-12-31);
    # orchestrator keeps a two-line forwarder, so this has to read the owner.
    tree = ast.parse(Path(result_assembly.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "_finalize_browser_registration":
            assert (node.end_lineno or 0) - node.lineno + 1 < 140
            return
    raise AssertionError("_finalize_browser_registration not found")


def test_resolve_registration_country_priority_and_tag_fallback():
    from sms_tool.proxy.entry import resolve_registration_country

    proxy_no_tag = "http://gwbc-abc-session-xyz:pw@proxy.proxy302.com:2222"
    assert resolve_registration_country(proxy_no_tag, measured_country="in", affinity_country="US") == "IN"
    assert resolve_registration_country(proxy_no_tag, measured_country="", affinity_country="us") == "US"
    assert resolve_registration_country(proxy_no_tag, measured_country="not-a-code", affinity_country="") == ""
    tagged = "http://user-country-JP-session-abc:pw@proxy.example.com:8080"
    assert resolve_registration_country(tagged, measured_country="", affinity_country="") == "JP"
