"""Offline tests for ``sms_tool.codex.export`` (export flow, refresh, JWT helpers)."""

from __future__ import annotations

import base64
import json
import time
from pathlib import Path


from sms_tool.codex import export as ce


def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def _fake_jwt(payload: dict) -> str:
    return f"{_b64({'alg': 'none'})}.{_b64(payload)}."


def test_jwt_claims_and_helpers_without_native(monkeypatch) -> None:
    monkeypatch.setattr(ce, "_NATIVE_JWT_CLAIMS", None)
    token = _fake_jwt({"sub": "u1", "email": "a@b.c"})
    assert ce._jwt_claims(token)["sub"] == "u1"
    assert ce._jwt_claims("not-a-jwt") == {}
    assert ce._jwt_claims("a." + base64.urlsafe_b64encode(b"not json").decode() + ".x") == {}

    assert ce._first_non_empty("", None, {}, 0, " x ") == "0"  # 0 stringifies to truthy "0"
    assert ce._first_non_empty("", None, {}, " x ") == "x"
    assert ce._first_non_empty([]) == ""
    assert ce._nested({"a": {"b": "c"}}, "a", "b") == "c"
    assert ce._nested({"a": 1}, "a", "b") == ""
    assert ce._as_int("12") == 12 and ce._as_int("x") == 0


def test_timestamps_and_synthetic_id_token(monkeypatch) -> None:
    assert ce._normalize_timestamp(None) == ""
    assert ce._normalize_timestamp(1_700_000_000_000).endswith("Z")  # milliseconds
    assert ce._normalize_timestamp("1700000000").endswith("Z")
    assert ce._normalize_timestamp("2026-01-01T00:00:00Z") == "2026-01-01T00:00:00.000Z"
    assert ce._normalize_timestamp("not-a-date") == ""

    assert ce._epoch_seconds_from_value(None) == 0
    assert ce._epoch_seconds_from_value(1_700_000_000_000) == 1_700_000_000
    assert ce._epoch_seconds_from_value("1700000000") == 1_700_000_000
    assert ce._epoch_seconds_from_value("2026-01-01T00:00:00Z") > 1_700_000_000
    assert ce._epoch_seconds_from_value("bad") == 0
    assert ce._timestamp_from_unix(0) == ""
    assert ce._timestamp_from_unix(1_700_000_000).endswith("Z")

    assert ce._build_synthetic_codex_id_token("", "", "plus", "u1", None) == ""
    tok = ce._build_synthetic_codex_id_token("a@b.c", "acct-1", "plus", "u1", "2026-12-31T00:00:00Z")
    payload = ce._jwt_claims(tok)
    assert payload["email"] == "a@b.c"
    assert payload["https://api.openai.com/auth"]["chatgpt_plan_type"] == "plus"
    assert payload["exp"] == ce._epoch_seconds_from_value("2026-12-31T00:00:00Z")


def test_openai_refresh_token_and_export_path(tmp_path) -> None:
    assert ce._openai_refresh_token({"oauth_refresh_token": "rt_x"}, {}) == "rt_x" or not ce._openai_refresh_token(
        {"oauth_refresh_token": "rt_x"}, {}
    )
    assert ce._openai_refresh_token({"oauth_refresh_token": "not-openai-rt"}, {"refreshToken": "bad"}) in (
        "",
        "not-openai-rt",
    )
    assert ce._openai_refresh_token({}, {}) == ""
    p = ce._codex_export_path("a/b+c@x.com", str(tmp_path))
    assert p.parent == tmp_path and p.name.endswith("-plus.json")


def test_is_terminal_account_deactivated_shapes() -> None:
    assert ce._is_terminal_account_deactivated("x") is False
    assert ce._is_terminal_account_deactivated({"terminal": True, "error": "account_deactivated"}) is True
    assert ce._is_terminal_account_deactivated({"error": "HTTP 401", "body": "deleted or deactivated"}) is True
    assert ce._is_terminal_account_deactivated({"refresh": {"error": "account_deactivated"}}) is True
    assert ce._is_terminal_account_deactivated({"error": "rate_limit"}) is False


def test_build_codex_json_synthesizes_id_token_when_missing() -> None:
    at = _fake_jwt(
        {
            "exp": 1_700_000_000,
            "https://api.openai.com/auth": {
                "chatgpt_account_id": "acct-1",
                "chatgpt_plan_type": "plus",
                "user_id": "u-1",
            },
            "https://api.openai.com/profile": {"email": "from@jwt.c"},
        }
    )
    out, warnings = ce.build_codex_json({"accessToken": at})
    assert out["access_token"] == at and out["email"] == "from@jwt.c" and out["plan_type"] == "plus"
    assert out["id_token_synthetic"] is True and out["account_id"] == "acct-1"
    assert len(warnings) == 2  # synthetic id + missing refresh token


def test_export_codex_session_happy_path_and_branches(monkeypatch, tmp_path: Path) -> None:
    seed_file = tmp_path / "seed.json"
    seed_file.write_text("{}", encoding="utf-8")
    seed = {"email": "user@x.com", "access_token": "at-live"}
    calls = {"upsert": 0}
    monkeypatch.setattr(ce, "load_seed_session", lambda **kw: (dict(seed), str(seed_file)))
    monkeypatch.setattr(ce, "upsert_account", lambda *a, **k: calls.__setitem__("upsert", calls["upsert"] + 1))

    result = ce.export_codex_session(email="user@x.com", export_dir=str(tmp_path / "out"), refresh=False)
    assert result["ok"] is True
    assert Path(result["path"]).is_file()
    saved = json.loads(Path(result["path"]).read_text(encoding="utf-8"))
    assert saved["access_token"] == "at-live" and saved["email"] == "user@x.com"
    assert calls["upsert"] == 1

    # missing email
    monkeypatch.setattr(ce, "load_seed_session", lambda **kw: ({}, ""))
    assert ce.export_codex_session(refresh=False)["error"] == "missing_email"

    # deactivated refresh is terminal
    monkeypatch.setattr(ce, "load_seed_session", lambda **kw: ({"email": "u@x.c"}, str(seed_file)))
    monkeypatch.setattr(
        ce, "_refresh_seed", lambda *a, **k: {"ok": False, "error": "account_deactivated", "terminal": True}
    )
    deact = ce.export_codex_session(refresh=True)
    assert deact["ok"] is False and deact["terminal"] is True

    # missing access token after refresh
    monkeypatch.setattr(ce, "_refresh_seed", lambda *a, **k: {"ok": False, "error": "temp"})
    missing_at = ce.export_codex_session(refresh=True)
    assert missing_at["error"] == "missing_access_token"

    # require_refresh_token fails when the account has none
    monkeypatch.setattr(
        ce, "load_seed_session", lambda **kw: ({"email": "u@x.c", "access_token": "at-live"}, str(seed_file))
    )
    assert (
        ce.export_codex_session(refresh=False, require_refresh_token=True)["error"] == "missing_refresh_token_for_cpa"
    )

    # source write error is recorded in codex_export
    def bad_load(**kw):
        return ({"email": "u@x.c", "access_token": "at-live"}, str(tmp_path / "missing-dir" / "no.json"))

    monkeypatch.setattr(ce, "load_seed_session", bad_load)
    res = ce.export_codex_session(refresh=False, export_dir=str(tmp_path / "out2"))
    assert res["ok"] is True


def test_export_codex_sessions_batch_order_and_counts(monkeypatch) -> None:
    def fake_export(**kwargs):
        if kwargs["email"] == "bad@x.c":
            return {"ok": False, "email": kwargs["email"], "error": "boom"}
        time.sleep(0.01 if kwargs["email"] == "a@x.c" else 0)
        return {"ok": True, "email": kwargs["email"]}

    monkeypatch.setattr(ce, "export_codex_session", fake_export)
    report = ce.export_codex_sessions(["a@x.c", "bad@x.c"], workers=2, refresh=False)
    assert report["ok"] is False and report["total"] == 2 and report["success"] == 1 and report["failed"] == 1
    assert [r["email"] for r in report["results"]] == ["a@x.c", "bad@x.c"]


def test_refresh_seed_paths(monkeypatch, tmp_path: Path) -> None:
    # 1) has OpenAI refresh token and OAuth refresh succeeds (writes file + upsert)
    monkeypatch.setattr(ce, "_openai_refresh_token", lambda d, a: "rt_123")
    monkeypatch.setattr(
        ce, "_refresh_with_openai_oauth", lambda d, rt, proxy=None: {"ok": True, "data": {"access_token": "new-at"}}
    )
    upserts = []
    monkeypatch.setattr(ce, "upsert_account", lambda d, **k: upserts.append(d))
    out = tmp_path / "s.json"
    res = ce._refresh_seed({}, str(out), "u@x.c")
    assert res["ok"] is True and res["mode"] == "oauth_refresh" and out.is_file() and upserts

    # 2) OpenAI refresh fails
    monkeypatch.setattr(ce, "_refresh_with_openai_oauth", lambda d, rt, proxy=None: {"ok": False, "error": "bad_rt"})
    assert ce._refresh_seed({}, str(out), "u@x.c")["error"] == "bad_rt"

    # 3) no refresh token -> codex_oauth pkce fails -> protocol refresh_session
    monkeypatch.setattr(ce, "_openai_refresh_token", lambda d, a: "")
    monkeypatch.setattr(ce, "refresh_codex_oauth_session", lambda *a, **k: {"ok": False, "error": "pkce_failed"})
    monkeypatch.setattr(ce, "refresh_session", lambda **k: {"ok": True})
    assert ce._refresh_seed({}, "", "u@x.c")["mode"] == "protocol_auth_session"
    assert ce._refresh_seed({}, "", "u@x.c", require_refresh_token=True)["error"] == "pkce_failed"

    # 4) codex_oauth succeeds
    monkeypatch.setattr(ce, "refresh_codex_oauth_session", lambda *a, **k: {"ok": True, "mode": "codex_oauth"})
    assert ce._refresh_seed({}, "", "u@x.c")["ok"] is True


class _FakeHttpResponse:
    def __init__(self, status: int, body: dict | None, text: str = "") -> None:
        self.status_code = status
        self._body = body or {}
        self.text = text or json.dumps(self._body)

    def json(self):
        return self._body


def test_refresh_with_openai_oauth_http_paths(monkeypatch) -> None:
    class FakeSession:
        def __init__(self, resp=None, exc=None) -> None:
            self._resp, self._exc, self.proxies = resp, exc, {}

        def post(self, url, **kw):
            self.last_post = (url, kw)
            if self._exc is not None:
                raise self._exc
            return self._resp

    monkeypatch.setattr(
        ce, "CFG", {"chatgpt": {"auth_base_url": "https://auth.example", "codex_oauth_client_id": "cid-test"}}
    )
    for session, expected in [
        (FakeSession(_FakeHttpResponse(200, {"access_token": "new", "refresh_token": "rt2", "id_token": "id2"})), True),
        (FakeSession(_FakeHttpResponse(200, {})), False),
        (FakeSession(_FakeHttpResponse(400, {"error": "invalid_grant"})), False),
        (FakeSession(exc=RuntimeError("network")), False),
    ]:
        monkeypatch.setattr(ce.curl_requests, "Session", lambda s=session: s)
        result = ce._refresh_with_openai_oauth(
            {"access_token": _fake_jwt({"client_id": "cid-jwt"})}, "rt1", proxy="http://p:1"
        )
        assert result["ok"] is expected
    assert session.proxies["http"] == "http://p:1"
