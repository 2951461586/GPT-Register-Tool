"""Offline contract tests for the Browser302 cloud CDP session adapter."""

from __future__ import annotations

import json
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
from sms_tool.registration_drivers.external_sessions import managed as managed_mod
from sms_tool.registration_drivers.external_sessions.managed import curl_requests

CdpUrl = "wss://app.browser302.com/cdp/test-api-key/sess-1"


@pytest.fixture(autouse=True)
def _isolate_pending_delete_queue(monkeypatch, tmp_path):
    monkeypatch.setattr(managed_mod, "runtime_dir", lambda _cfg: tmp_path)


class _Resp:
    def __init__(self, payload, status_code=200, headers=None):
        self._payload = payload
        self.status_code = status_code
        self.headers = headers or {}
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


def test_request_ids_are_captured_for_create_and_delete():
    session, _ = _make_session()
    created = _Resp({"sessionId": "sess-req", "cdpUrl": CdpUrl, "requestId": "req_create_1"}, status_code=201)
    with patch.object(curl_requests, "request", return_value=created):
        session.__enter__()
    assert session.last_create_request_id == "req_create_1"
    deleted = _Resp({"ok": True}, status_code=200, headers={"X-Request-Id": "req_del_1"})
    with patch.object(curl_requests, "request", return_value=deleted):
        session.close()
    assert session.last_delete_request_id == "req_del_1"


def test_create_failure_detail_includes_request_id_from_header():
    session, _ = _make_session()
    failed = _Resp({"code": "DYNAMIC_TRAFFIC_EXHAUSTED"}, status_code=402, headers={"X-Request-Id": "req_fail_1"})
    with patch.object(curl_requests, "request", return_value=failed):
        with pytest.raises(BrowserRegistrationError) as exc_info:
            session.__enter__()
    assert exc_info.value.detail == "DYNAMIC_TRAFFIC_EXHAUSTED:req=req_fail_1"
    assert session.last_create_request_id == "req_fail_1"
    session.close()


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


def test_data_saver_defaults_off_for_browser302_and_explicit_true_wins():
    s1, _ = _make_session()
    assert s1.data_saver_config.enabled is False
    assert s1.data_saver_config.asset_cache_enabled is False
    cfg_on: dict[str, Any] = _config()
    cfg_on["registration"]["browser_data_saver"] = {"enabled": True, "asset_cache_enabled": True}
    s_on = Browser302BrowserSession(
        config=cfg_on, proxy=None, headless=True, timeout_ms=60000, locale="en-US", timezone_id="America/New_York"
    )
    assert s_on.data_saver_config.enabled is True
    assert s_on.data_saver_config.asset_cache_enabled is True


def test_create_payload_uses_general_container_fingerprint_and_per_session_group():
    s1, _ = _make_session(platform="Clean", group="my-group")
    p1 = s1._build_create_payload()
    assert p1["platform"] == "clean"  # normalised; server also accepts "general"
    assert p1["groupId"] == p1["group"]
    assert p1["group"].startswith("my-group-") and len(p1["group"]) == len("my-group-") + 10
    # locale/timezone live under the new fingerprint object, not top-level.
    assert "locale" not in p1 and "timezone" not in p1
    assert p1["fingerprint"]["locale"] == "en-US" and p1["fingerprint"]["timezone"] == "America/New_York"

    s2, _ = _make_session()
    p2 = s2._build_create_payload()
    assert p2["platform"] == "general"
    assert p2["groupId"].startswith("gpt-reg-")
    assert p2["groupId"] != p1["groupId"]  # unique per cloud session
    # Default native UA avoids 159/152 JXL Accept & SharedWorker UA split (server ffa40d2d).
    assert "userAgent" not in p2["fingerprint"]

    s_native, _ = _make_session(user_agent="native")
    assert "userAgent" not in s_native._build_create_payload()["fingerprint"]

    s_152, _ = _make_session(user_agent="chrome152")
    assert "Chrome/152.0.0.0" in s_152._build_create_payload()["fingerprint"]["userAgent"]

    with patch.dict(os.environ, {"BROWSER302_USER_AGENT": "native"}):
        s_env, _ = _make_session(user_agent="chrome152")
        assert "userAgent" not in s_env._build_create_payload()["fingerprint"]


def test_browser_access_token_probe_sends_oai_device_id_and_accept():
    from sms_tool.registration_drivers.browser_flow.session import _browser_access_token_probe

    captured: dict[str, Any] = {}

    class FakeBrowser:
        page = None

        def fetch_json(self, url, **kwargs):
            captured.update(kwargs)
            return {"status": 200, "body": {"ok": True}}

    _browser_access_token_probe(FakeBrowser(), {"access_token": "at1", "device_id": "dev-123"}, timeout=5)
    headers = captured["headers"]
    assert headers["oai-device-id"] == "dev-123"
    assert headers["Accept"] == "application/json"
    assert headers["Authorization"] == "Bearer at1"


def test_create_payload_fingerprint_config_merges_without_overriding_explicit_values():
    s, _ = _make_session(
        isolate_group_per_session=False,
        fingerprint={"timezone": "Asia/Kolkata", "osPlatform": "Win32", "viewport": {"width": 1280, "height": 800}},
    )
    p = s._build_create_payload()
    assert p["group"] == p["groupId"] == "gpt-reg"
    assert p["fingerprint"] == {
        "timezone": "Asia/Kolkata",
        "locale": "en-US",
        "osPlatform": "Win32",
        "viewport": {"width": 1280, "height": 800},
    }


def test_remote_cdp_fetch_json_never_uses_local_request_context():
    s, _ = _make_session()
    assert s._request_context_uses_session_egress is False
    fake_req = MagicMock()
    fake_req.get.side_effect = AssertionError("local request context must not be used on remote CDP")
    fake_page = MagicMock()
    fake_page.url = "https://chatgpt.com/"
    fake_page.is_closed.return_value = False
    fake_page.evaluate.return_value = {"status": 200, "body": {"accessToken": "cloud-at"}}
    s.page = fake_page
    s.context = SimpleNamespace(pages=[fake_page], request=fake_req)
    with (
        patch.object(s, "ensure_chatgpt_context", return_value=True),
        patch.object(s, "select_live_page", return_value=fake_page),
    ):
        out = s.fetch_json("https://chatgpt.com/api/auth/session")
    assert out["status"] == 200 and out["body"]["accessToken"] == "cloud-at"
    fake_req.get.assert_not_called()


def test_browser302_skips_js_stealth_by_default_and_allows_ab_opt_in():
    from sms_tool.registration_drivers.stealth import apply_playwright_stealth as real_apply

    res = real_apply(SimpleNamespace(), None, label="t", provider_prefix="browser302")
    assert res == {"playwright_stealth": False, "reason": "skipped_for_provider"}

    # Default session _adopt_browser path keeps skip result; opt-in re-applies.
    s_default, _ = _make_session()
    ctx = MagicMock()
    page = MagicMock()
    browser = MagicMock(contexts=[ctx])
    ctx.pages = [page]
    with patch.object(
        managed_mod,
        "apply_playwright_stealth",
        return_value={"playwright_stealth": False, "reason": "skipped_for_provider"},
    ) as pw_s:
        Browser302BrowserSession._adopt_browser(s_default, browser)
    assert pw_s.call_count == 1  # default keeps base skipped result, no opt-in re-apply

    # When stealth layer returns skipped_for_provider and opt-in is true, second apply fires.
    s_opt, _ = _make_session(playwright_stealth=True)
    ctx2 = MagicMock()
    ctx2.pages = [MagicMock()]
    browser2 = MagicMock(contexts=[ctx2])
    with patch.object(
        managed_mod,
        "apply_playwright_stealth",
        side_effect=[
            {"playwright_stealth": False, "reason": "skipped_for_provider"},
            {"playwright_stealth": True},
        ],
    ) as pw2:
        Browser302BrowserSession._adopt_browser(s_opt, browser2)
    assert pw2.call_count == 2
    assert s_opt.stealth_status == {"playwright_stealth": True}


def test_humanize_mode_whitelist_rejects_typos_and_allows_turbo():
    s_typo, _ = _make_session(humanize_mode="guad")
    assert "humanize" not in s_typo._build_create_payload()
    s_turbo, _ = _make_session(humanize_mode="turbo")
    assert s_turbo._build_create_payload()["humanize"] == "turbo"


def test_humanize_off_is_forwarded_explicitly_and_default_stays_omitted():
    s_default, _ = _make_session()
    assert "humanize" not in s_default._build_create_payload()
    for value in ("off", "OFF", "0", "false", "none"):
        s_off, _ = _make_session(humanize_mode=value)
        assert s_off._build_create_payload()["humanize"] == "off"


def test_delete_timeout_and_orphan_queue_retry_without_persisting_secrets():
    session, _ = _make_session()
    session.api_base = "https://app.browser302.com"
    session.api_key = "test-api-key"
    session.session_id = "sess-orphan"
    with patch.object(curl_requests, "request", side_effect=RuntimeError("network down")) as req:
        session.close()
    assert req.call_args.kwargs["timeout"] == 6.0
    qpath = session._pending_queue_path()
    raw = qpath.read_text(encoding="utf-8")
    assert "sess-orphan" in raw and "test-api-key" not in raw and "proxy" not in raw.lower()

    # Next session open retries the stale DELETE once (succeeds -> queue cleared), then creates a new session.
    s2, _ = _make_session()
    created = _Resp({"sessionId": "sess-new", "cdpUrl": CdpUrl}, status_code=201)
    with patch.object(curl_requests, "request", side_effect=[_Resp({"ok": True}), created]) as req2:
        s2.__enter__()
    methods = [(c.args[0], c.kwargs.get("timeout")) for c in req2.call_args_list]
    assert methods[0] == ("DELETE", 4.0)
    assert methods[1][0] == "POST"
    assert json.loads(qpath.read_text(encoding="utf-8")) == []
