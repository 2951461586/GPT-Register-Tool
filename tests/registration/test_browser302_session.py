"""Offline contract tests for the Browser302 cloud CDP session adapter."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sms_tool.config import ConfigError, validate_config, validate_registration_driver_config
from sms_tool.kernel.driver_env import driver_capabilities, normalize_registration_driver
from sms_tool.registration_drivers.base import BrowserRegistrationError
from sms_tool.registration_drivers.external_sessions import (
    Browser302BrowserSession,
    create_browser_session,
)
from sms_tool.registration_drivers.external_sessions.managed import curl_requests

CdpUrl = "wss://app.browser302.com/cdp/test-api-key/sess-1"


class _Resp:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.content = b"{}" if payload is not None else b""

    def json(self):
        if self._payload is None:
            raise ValueError("non-json body")
        return self._payload


def _config(**driver_overrides):
    driver = {"api_key": "test-api-key"}
    driver.update(driver_overrides)
    return {"registration": {"drivers": {"browser302": driver}}}


def _make_session(proxy=None, **driver_overrides):
    session: Any = Browser302BrowserSession(
        config=_config(**driver_overrides),
        proxy=proxy,
        headless=True,
        timeout_ms=60000,
        locale="en-US",
        timezone_id="America/New_York",
    )
    fake_browser = object()

    def _fake_start():
        session._playwright = SimpleNamespace(
            chromium=SimpleNamespace(connect_over_cdp=MagicMock(return_value=fake_browser))
        )

    session._start_playwright = MagicMock(side_effect=_fake_start)
    session._adopt_browser = MagicMock()
    session._close_connection = MagicMock()
    return session, fake_browser


def test_driver_registry_and_factory_dispatch():
    assert normalize_registration_driver("browser302") == "browser302"
    assert normalize_registration_driver("b302") == "browser302"
    assert driver_capabilities("browser302")["supports_profile_persistence"] is False
    assert Browser302BrowserSession.release_account_context is None
    assert Browser302BrowserSession.renew_account_context is None

    session = create_browser_session(
        "browser302",
        config=_config(),
        proxy=None,
        headless=True,
        timeout_ms=60000,
        locale="en-US",
        timezone_id="America/New_York",
    )
    assert isinstance(session, Browser302BrowserSession)


def test_example_config_stays_valid_and_uses_bool_flags():
    import json

    example = json.loads(Path("config.example.json").read_text(encoding="utf-8"))
    browser302_cfg = example["registration"]["drivers"]["browser302"]
    assert browser302_cfg["api_key"] == ""  # never ship a real key in config templates
    assert isinstance(browser302_cfg["use_lane_proxy"], bool)
    validate_config(example)


def test_preflight_requires_api_key_but_accepts_environment_secret():
    with pytest.raises(ConfigError, match="browser302_api_key_missing"):
        validate_registration_driver_config({"registration": {}}, "browser302")

    with patch.dict(os.environ, {"BROWSER302_API_KEY": "test-api-key"}, clear=False):
        assert validate_registration_driver_config({"registration": {}}, "browser302") == "browser302"


def test_lane_proxy_payload_forwards_proxy_url_without_guard_default_and_cleans_up(caplog):
    proxy = "proxy.example.com:8080:user-test:pass-test"
    session, _ = _make_session(proxy)
    created = _Resp(
        {
            "ok": True,
            "sessionId": "sess-1",
            "cdpUrl": CdpUrl,
            "ownerTakeoverUrl": "https://app.browser302.com/?env=sess-1",
            "liveViewUrl": "https://app.browser302.com/?share=abc&role=va-masked",
        },
        status_code=201,
    )
    with patch.object(curl_requests, "request", side_effect=[created, _Resp({"ok": True})]) as req:
        with caplog.at_level(logging.INFO):
            assert session.__enter__() is session

        method, url = req.call_args_list[0].args[:2]
        assert method == "POST" and url == "https://app.browser302.com/api/v1/sessions"
        kwargs = req.call_args_list[0].kwargs
        assert kwargs["headers"]["Authorization"] == "Bearer test-api-key"
        body = kwargs["json"]
        assert body["proxyUrl"].startswith("http://") and body["proxyUrl"].endswith("@proxy.example.com:8080")
        assert "proxy" not in body  # do not ask for cloud residential traffic when lane proxy is forwarded
        assert "humanize" not in body  # guard brake must not be silently enabled
        assert body["country"] == "US"
        session._adopt_browser.assert_called_once()

        # Never leak the cdpUrl (embeds API key) or upstream proxy password into logs.
        assert "test-api-key" not in caplog.text
        assert "pass-test" not in caplog.text
        assert session.owner_takeover_url in caplog.text

        session.close()
        session.close()  # idempotent: session_id already cleared
        calls = req.call_args_list[1:]
        assert len(calls) == 1
        assert calls[0].args[0] == "DELETE"
        assert calls[0].args[1].endswith("/api/v1/sessions/sess-1?delete=1")


def test_cloud_residential_mode_and_explicit_humanize_mode():
    session, _ = _make_session(proxy="http://u:p@proxy.example.com:8080", use_lane_proxy=False, humanize_mode="guard")
    created = _Resp({"sessionId": "s2", "cdpUrl": CdpUrl}, status_code=201)
    with patch.object(curl_requests, "request", return_value=created) as req:
        session.__enter__()
        body = req.call_args.kwargs["json"]
        assert body["proxy"] == "residential"
        assert "proxyUrl" not in body
        assert body["humanize"] == "guard"


def test_create_failure_surfaces_provider_code_without_session_leak():
    session, _ = _make_session()
    failed = _Resp({"ok": False, "code": "DYNAMIC_TRAFFIC_EXHAUSTED", "error": "no traffic"}, status_code=402)
    with patch.object(curl_requests, "request", return_value=failed) as req:
        with pytest.raises(BrowserRegistrationError) as exc_info:
            session.__enter__()
        assert exc_info.value.code == "browser302_session_create_failed"
        assert exc_info.value.detail == "DYNAMIC_TRAFFIC_EXHAUSTED"
        session.close()
        assert req.call_count == 1  # no sessionId -> no DELETE needed


def test_cdp_connect_failure_deletes_cloud_session():
    session, _ = _make_session()
    created = _Resp({"sessionId": "sess-fail", "cdpUrl": CdpUrl}, status_code=201)
    session._playwright = None

    def _start():
        session._playwright = SimpleNamespace(
            chromium=SimpleNamespace(connect_over_cdp=MagicMock(side_effect=RuntimeError("handshake failed")))
        )

    session._start_playwright = MagicMock(side_effect=_start)
    with patch.object(curl_requests, "request", side_effect=[created, _Resp({"ok": True})]) as req:
        with pytest.raises(BrowserRegistrationError) as exc_info:
            session.__enter__()
        assert exc_info.value.code == "browser302_connect_failed"
        assert req.call_args_list[-1].args[0] == "DELETE"
        assert session.session_id == ""


def test_keep_browser_open_skips_session_delete():
    session, _ = _make_session(keep_browser_open=True)
    created = _Resp({"sessionId": "sess-keep", "cdpUrl": CdpUrl}, status_code=201)
    with patch.object(curl_requests, "request", return_value=created) as req:
        session.__enter__()
        session.close()
        assert req.call_count == 1
        session._close_connection.assert_called_once_with(keep_browser_open=True)


def test_slow_cloud_session_create_logs_warning_without_secrets(caplog):
    from sms_tool.registration_drivers.external_sessions import managed

    session, _ = _make_session()
    created = _Resp({"sessionId": "sess-slow", "cdpUrl": CdpUrl}, status_code=201)
    with (
        patch.object(curl_requests, "request", return_value=created),
        patch.object(managed.time, "monotonic", side_effect=[0.0, 35.0]),
        caplog.at_level(logging.WARNING),
    ):
        session.__enter__()
    assert "Browser302 cloud session create slow" in caplog.text
    assert "sess-slow" in caplog.text
    assert "test-api-key" not in caplog.text


def test_session_delete_failure_is_logged_and_not_raised(caplog):
    session, _ = _make_session()
    session.api_base = "https://app.browser302.com"
    session.api_key = "test-api-key"
    session.session_id = "sess-delete-fail"
    with (
        patch.object(curl_requests, "request", side_effect=RuntimeError("network down")),
        caplog.at_level(logging.WARNING),
    ):
        session.close()
    assert "Browser302 cloud session delete failed (sess-delete-fail): RuntimeError" in caplog.text
    assert session.session_id == ""
    assert "test-api-key" not in caplog.text


def test_session_delete_http_error_is_logged(caplog):
    session, _ = _make_session()
    session.api_base = "https://app.browser302.com"
    session.api_key = "test-api-key"
    session.session_id = "sess-delete-500"
    with (
        patch.object(curl_requests, "request", return_value=_Resp({"ok": False}, status_code=500)),
        caplog.at_level(logging.WARNING),
    ):
        session.close()
    assert "Browser302 cloud session delete failed (sess-delete-500): http_500" in caplog.text
