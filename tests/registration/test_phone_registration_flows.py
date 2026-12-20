"""Offline coverage for the refactored phone registration flow and its stage helpers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sms_tool.phone import registration as phone_reg


def _response(status=200, body=None, *, url="", headers=None):
    return SimpleNamespace(
        status_code=status,
        url=url,
        headers=headers or {},
        text="" if body is None else str(body),
        json=lambda: body if body is not None else {},
    )


class _Session:
    def __init__(self):
        self.proxies = {}
        self.closed = False

    def close(self):
        self.closed = True


class _SmsClient:
    def __init__(self, *, number=("+15550001234",), code: str | None = "123456", fail_number=False, code_error=False):
        self.number = number
        self.code = code
        self.fail_number = fail_number
        self.code_error = code_error
        self.cancelled: list[object] = []
        self.completed: list[object] = []

    def get_number(self, service="dr", country=""):
        if self.fail_number:
            raise RuntimeError("out of stock")
        return SimpleNamespace(phone=self.number[0], activation_id="act-1")

    def wait_for_code(self, handle, timeout=180, poll_interval=5):
        if self.code_error:
            raise RuntimeError("wait failed")
        return self.code

    def cancel(self, handle):
        self.cancelled.append(handle)

    def complete(self, handle):
        self.completed.append(handle)


def _base_ctx(monkeypatch):
    monkeypatch.setattr(phone_reg, "tl", lambda: SimpleNamespace(clear=lambda: None))
    monkeypatch.setattr(phone_reg, "select_auth_fingerprint", lambda rotate=True: None)
    monkeypatch.setattr(
        phone_reg,
        "current_config_data",
        lambda: {"chatgpt": {"auth_base_url": "https://auth.example", "chat_base_url": "https://chat.example"}},
    )
    monkeypatch.setattr(phone_reg, "_emit", lambda *args, **kwargs: None)
    monkeypatch.setattr(phone_reg, "tick", lambda *args, **kwargs: None)
    monkeypatch.setattr(phone_reg, "tock", lambda *args, **kwargs: None)
    monkeypatch.setattr(phone_reg, "safe_tock", lambda *args, **kwargs: None)
    monkeypatch.setattr(phone_reg, "print_timings", lambda: None)
    monkeypatch.setattr(phone_reg, "timing_summary", lambda: {"total_seconds": 1.0})
    monkeypatch.setattr(phone_reg, "import_sentinel_cookies", lambda *args, **kwargs: None)
    monkeypatch.setattr(phone_reg, "openai_auth_headers", lambda *args, **kwargs: {"User-Agent": "ua"})
    monkeypatch.setattr(phone_reg, "auth_impersonate", lambda: "chrome146")
    monkeypatch.setattr(phone_reg, "curl_requests", SimpleNamespace(Session=_Session))


def test_provider_selection_uses_reuse_helpers(monkeypatch):
    from sms_tool.phone import reuse, sms_providers

    monkeypatch.setattr(reuse, "_phone_source", lambda cfg: "smsbower")
    monkeypatch.setattr(reuse, "_provider_cfg", lambda cfg, provider: {"country": "12", "endpoint": "https://endpoint"})
    monkeypatch.setattr(reuse, "_provider_api_key", lambda cfg, provider: "env-key")
    provider, section, key, endpoint = phone_reg._provider_selection({"source": "smsbower"}, "override")
    assert (provider, key, endpoint) == ("smsbower", "override", "https://endpoint")
    assert section["country"] == "12"
    provider, section, key, endpoint = phone_reg._provider_selection({"source": "smsbower"}, "")
    assert key == "env-key"
    assert sms_providers.default_endpoint("smsbower")


def test_select_proxy_and_response_data(monkeypatch):
    from sms_tool.phone import phone_proxy

    monkeypatch.setattr(phone_proxy, "select_phone_proxy", lambda *a, **k: {"ok": True, "proxy": "p1"})
    assert phone_reg._select_phone_register_proxy(None, country="38", provider="smsbower", provider_cfg={}) == {
        "ok": True,
        "proxy": "p1",
    }

    def boom(*a, **k):
        raise ValueError("bad config")

    monkeypatch.setattr(phone_proxy, "select_phone_proxy", boom)
    assert phone_reg._select_phone_register_proxy(None, country="38", provider="smsbower", provider_cfg={}) == {
        "ok": False,
        "error": "phone_proxy_select_failed:bad config",
    }

    assert phone_reg._phone_response_data(_response(200, {"ok": True})) == {"ok": True}
    broken = SimpleNamespace(text="plain-text", json=lambda: (_ for _ in ()).throw(ValueError("not json")))
    assert phone_reg._phone_response_data(broken) == {"_raw": "plain-text"}


def test_auth_flow_posts_expected_sequence(monkeypatch):
    calls: list[tuple[str, str, dict]] = []

    def request_with_retry(session, method, url, **kwargs):
        calls.append((method, url, kwargs))
        if url.endswith("/api/auth/csrf"):
            return _response(200, {"csrfToken": "csrf-1"})
        if "signin/openai" in url:
            return _response(200, {"url": "https://auth.example/api/accounts/authorize?x=1"})
        return _response(200, {}, url="https://chat.example/")

    monkeypatch.setattr(phone_reg, "request_with_retry", request_with_retry)
    monkeypatch.setattr(phone_reg, "json_or_raw", lambda resp, limit=1000: resp.json())
    response = phone_reg._phone_auth_flow(
        _Session(),
        {"User-Agent": "ua"},
        auth_base="https://auth.example",
        chat_base="https://chat.example",
        did="did-1",
        session_logging_id="log-1",
        phone="+15550001234",
    )
    assert response.url == "https://chat.example/"
    assert [c[1] for c in calls][0].endswith("/create-account")
    assert "csrfToken=csrf-1" in calls[2][2]["data"]
    assert "device_id=did-1" in calls[3][1]


def test_user_register_success_and_failure_paths(monkeypatch):
    monkeypatch.setattr(
        phone_reg,
        "issue_sentinel_flow",
        lambda **kwargs: SimpleNamespace(token="st", so_token="so"),
    )
    monkeypatch.setattr(
        phone_reg, "_auth_request_headers", lambda base, **kwargs: {"X-Sentinel": kwargs.get("sentinel_token", "")}
    )
    monkeypatch.setattr(phone_reg, "json_or_raw", lambda resp, limit=1000: resp.json())
    results = [_response(200, {"ok": True}), _response(400, {"error": {"message": "exists"}})]
    monkeypatch.setattr(phone_reg, "request_with_retry", lambda *a, **k: results.pop(0))
    ok, payload, sentinel = phone_reg._phone_user_register(
        _Session(),
        {"User-Agent": "ua"},
        auth_base="https://auth",
        did="did",
        phone="+1555",
        password="pw",
        sentinel_data={"oai_did": "did"},
        config={},
        proxy="",
    )
    assert ok is True and payload == {"ok": True}
    assert sentinel["sentinel_token"] == "st" and sentinel["oai_did"] == "did"

    ok, payload, sentinel = phone_reg._phone_user_register(
        _Session(),
        {"User-Agent": "ua"},
        auth_base="https://auth",
        did="did",
        phone="+1555",
        password="pw",
        sentinel_data={},
        config={},
        proxy="",
    )
    assert ok is False and payload == "user_register: exists"


def test_validate_otp_success_and_failure(monkeypatch):
    monkeypatch.setattr(phone_reg, "_auth_request_headers", lambda base, **kwargs: {})
    results = [
        _response(200, {"continue_url": "https://auth/continue"}),
        _response(400, {"error": {"message": "bad code"}}),
    ]
    monkeypatch.setattr(phone_reg, "request_with_retry", lambda *a, **k: results.pop(0))
    ok, payload, continue_url = phone_reg._phone_validate_otp(
        _Session(), {"User-Agent": "ua"}, auth_base="https://auth", did="did", sms_code="123456", sentinel_token="st"
    )
    assert ok is True and continue_url == "https://auth/continue"
    ok, payload, continue_url = phone_reg._phone_validate_otp(
        _Session(), {"User-Agent": "ua"}, auth_base="https://auth", did="did", sms_code="000000", sentinel_token="st"
    )
    assert ok is False and payload == "phone_otp_validate: bad code"


def test_create_account_success_and_failure(monkeypatch):
    monkeypatch.setattr(
        phone_reg,
        "issue_sentinel_flow",
        lambda **kwargs: SimpleNamespace(token="tok", so_token="so"),
    )
    monkeypatch.setattr(phone_reg, "_auth_request_headers", lambda base, **kwargs: {})
    results = [_response(200, {"ok": True}), _response(500, {"error": {"message": "boom"}})]
    monkeypatch.setattr(phone_reg, "request_with_retry", lambda *a, **k: results.pop(0))
    ok, payload, sentinel = phone_reg._phone_create_account(
        _Session(),
        {"User-Agent": "ua"},
        {"oai_did": "did"},
        auth_base="https://auth",
        did="did",
        full_name="Test User",
        birthdate="2000-01-01",
        continue_url="https://auth/continue",
        config={},
        proxy="",
    )
    assert ok is True and sentinel["sentinel_so_token"] == "so"
    ok, payload, sentinel = phone_reg._phone_create_account(
        _Session(),
        {"User-Agent": "ua"},
        sentinel,
        auth_base="https://auth",
        did="did",
        full_name="Test User",
        birthdate="2000-01-01",
        continue_url="",
        config={},
        proxy="",
    )
    assert ok is False and payload == "create_account: boom"


def test_fetch_auth_tokens_success_retry_and_error(monkeypatch):
    monkeypatch.setattr(phone_reg.time, "sleep", lambda seconds: None)
    responses = iter(
        [
            _response(200, {"access_token": "at-1"}),
            _response(200, {}),
            _response(200, {"accessToken": "at-2", "idToken": "id-2"}),
        ]
    )
    monkeypatch.setattr(phone_reg, "request_with_retry", lambda *a, **k: next(responses))
    monkeypatch.setattr(phone_reg, "json_or_raw", lambda resp, limit=1000: resp.json())
    assert phone_reg._phone_fetch_auth_tokens(_Session(), {}, chat_base="https://chat") == ("at-1", "")

    monkeypatch.setattr(phone_reg, "request_with_retry", lambda *a, **k: next(responses))
    assert phone_reg._phone_fetch_auth_tokens(_Session(), {}, chat_base="https://chat") == ("at-2", "id-2")

    def boom(*a, **k):
        raise RuntimeError("session failed")

    monkeypatch.setattr(phone_reg, "request_with_retry", boom)
    assert phone_reg._phone_fetch_auth_tokens(_Session(), {}, chat_base="https://chat") == ("", "")


def test_codex_refresh_token_success_and_failure(monkeypatch):
    from sms_tool.codex import oauth as codex_oauth

    monkeypatch.setattr(
        codex_oauth,
        "collect_codex_oauth_tokens",
        lambda **kwargs: {"tokens": {"refresh_token": "rt-1"}},
    )
    assert phone_reg._phone_codex_refresh_token(_Session(), "at", "did", "", "+1555") == "rt-1"

    def boom(**kwargs):
        raise RuntimeError("oauth down")

    monkeypatch.setattr(codex_oauth, "collect_codex_oauth_tokens", boom)
    assert phone_reg._phone_codex_refresh_token(_Session(), "at", "did", "", "+1555") == ""


def _patch_phone_success(monkeypatch, *, sms_client=None, auth_response=None):
    sms_client = sms_client or _SmsClient()
    _base_ctx(monkeypatch)
    monkeypatch.setattr(phone_reg, "_provider_selection", lambda cfg, api_key: ("smsbower", {}, "key", "endpoint"))
    monkeypatch.setattr(
        phone_reg,
        "_select_phone_register_proxy",
        lambda *a, **k: {"ok": True, "proxy": "p1", "region": "US", "ip": "1.2.3.4"},
    )
    from sms_tool.phone import reuse, smsbower

    monkeypatch.setattr(reuse, "rental_client", lambda provider, key, endpoint: sms_client)
    monkeypatch.setattr(reuse, "rental_handle_for", lambda provider, activation: "handle-1")
    monkeypatch.setattr(smsbower, "normalize_phone", lambda phone: "+15550001234")
    monkeypatch.setattr(
        phone_reg,
        "_phone_auth_flow",
        lambda *a, **k: auth_response or _response(200, {}, url="https://chat.example/welcome"),
    )
    monkeypatch.setattr(phone_reg, "_phone_user_register", lambda *a, **k: (True, {}, {"sentinel_token": "st"}))
    monkeypatch.setattr(phone_reg, "_phone_validate_otp", lambda *a, **k: (True, "", "https://auth/continue"))
    monkeypatch.setattr(phone_reg, "_phone_create_account", lambda *a, **k: (True, "", {"sentinel_so_token": "so"}))
    monkeypatch.setattr(phone_reg, "_phone_fetch_auth_tokens", lambda *a, **k: ("at-1", "id-1"))
    monkeypatch.setattr(phone_reg, "_phone_codex_refresh_token", lambda *a, **k: "rt-1")
    return sms_client


def test_run_phone_register_happy_path(monkeypatch):
    sms_client = _patch_phone_success(monkeypatch)
    result = phone_reg.run_phone_register()
    assert result["success"] is True
    assert result["email"] == "+15550001234"
    assert result["access_token"] == "at-1"
    assert result["refresh_token"] == "rt-1"
    assert result["activation_id"] == "act-1"
    assert sms_client.completed == ["handle-1"]


def test_run_phone_register_codex_oauth_disabled_and_proxy_failure(monkeypatch):
    _patch_phone_success(monkeypatch)
    result = phone_reg.run_phone_register(codex_oauth=False)
    assert result["success"] is True and result["refresh_token"] == ""

    _base_ctx(monkeypatch)
    monkeypatch.setattr(phone_reg, "_provider_selection", lambda cfg, api_key: ("smsbower", {}, "key", "endpoint"))
    monkeypatch.setattr(phone_reg, "_select_phone_register_proxy", lambda *a, **k: {"ok": False, "error": ""})
    result = phone_reg.run_phone_register()
    assert result["success"] is False
    assert "phone_proxy_unavailable" in result["error"]


def test_run_phone_register_failure_paths(monkeypatch):
    _base_ctx(monkeypatch)
    monkeypatch.setattr(phone_reg, "_provider_selection", lambda cfg, api_key: ("smsbower", {}, "key", "endpoint"))
    monkeypatch.setattr(phone_reg, "_select_phone_register_proxy", lambda *a, **k: {"ok": True, "proxy": ""})
    from sms_tool.phone import reuse, smsbower

    monkeypatch.setattr(smsbower, "normalize_phone", lambda phone: "+15550001234")

    # get_number failure
    failing = _SmsClient(fail_number=True)
    monkeypatch.setattr(reuse, "rental_client", lambda provider, key, endpoint: failing)
    monkeypatch.setattr(reuse, "rental_handle_for", lambda provider, activation: "h")
    result = phone_reg.run_phone_register()
    assert "smsbower_get_number_failed" in result["error"]

    # existing login redirect
    monkeypatch.setattr(reuse, "rental_client", lambda provider, key, endpoint: _SmsClient())
    monkeypatch.setattr(
        phone_reg, "_phone_auth_flow", lambda *a, **k: _response(200, {}, url="https://auth.example/log-in")
    )
    monkeypatch.setattr(phone_reg, "_is_existing_login_redirect", lambda url: True)
    result = phone_reg.run_phone_register()
    assert result["error"] == "phone_already_registered_or_login_redirect"

    # user register failure
    monkeypatch.setattr(phone_reg, "_is_existing_login_redirect", lambda url: False)
    monkeypatch.setattr(phone_reg, "_phone_user_register", lambda *a, **k: (False, "user_register: exists", {}))
    result = phone_reg.run_phone_register()
    assert result["error"] == "user_register: exists"

    # sms timeout
    timeout_client = _SmsClient(code=None)
    monkeypatch.setattr(reuse, "rental_client", lambda provider, key, endpoint: timeout_client)
    monkeypatch.setattr(phone_reg, "_phone_user_register", lambda *a, **k: (True, {}, {"sentinel_token": "st"}))
    result = phone_reg.run_phone_register()
    assert result["error"] == "sms_code_timeout"
    assert timeout_client.cancelled == ["h"]

    # validate failure + create failure
    monkeypatch.setattr(reuse, "rental_client", lambda provider, key, endpoint: _SmsClient())
    monkeypatch.setattr(phone_reg, "_phone_validate_otp", lambda *a, **k: (False, "phone_otp_validate: bad", ""))
    result = phone_reg.run_phone_register()
    assert result["error"] == "phone_otp_validate: bad"

    monkeypatch.setattr(phone_reg, "_phone_validate_otp", lambda *a, **k: (True, "", ""))
    monkeypatch.setattr(phone_reg, "_phone_create_account", lambda *a, **k: (False, "create_account: boom", {}))
    result = phone_reg.run_phone_register()
    assert result["error"] == "create_account: boom"

    # transport exception
    def boom(*a, **k):
        raise RuntimeError("transport down")

    monkeypatch.setattr(phone_reg, "_phone_auth_flow", boom)
    result = phone_reg.run_phone_register()
    assert result["error"].startswith("transport_error:")

    # no access token
    monkeypatch.setattr(
        phone_reg, "_phone_auth_flow", lambda *a, **k: _response(200, {}, url="https://chat.example/welcome")
    )
    monkeypatch.setattr(phone_reg, "_phone_create_account", lambda *a, **k: (True, "", {}))
    monkeypatch.setattr(phone_reg, "_phone_fetch_auth_tokens", lambda *a, **k: ("", ""))
    result = phone_reg.run_phone_register()
    assert result["error"] == "auth_session_no_token"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
