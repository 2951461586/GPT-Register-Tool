"""Dual-mode Python vs Rust parity tests for ``desktop_read_batch``."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from sms_tool.desktop import read as desktop_read


def _make_jwt(plan_type: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode("ascii")
    payload_bytes = json.dumps({"https://api.openai.com/auth": {"chatgpt_plan_type": plan_type}}).encode("utf-8")
    payload = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode("ascii")
    return f"{header}.{payload}.sig"


@pytest.fixture(autouse=True)
def _reset_caches():
    desktop_read._SESSION_PARSE_CACHE.clear()
    desktop_read._SESSION_SANITIZE_CACHE.clear()
    desktop_read._SESSION_STATE_CACHE.clear()
    yield
    desktop_read._SESSION_PARSE_CACHE.clear()
    desktop_read._SESSION_SANITIZE_CACHE.clear()
    desktop_read._SESSION_STATE_CACHE.clear()


def test_sanitize_raw_json_batch_parity_across_policy_and_edge_cases(monkeypatch):
    native = desktop_read._NATIVE_DESKTOP_READ_BATCH
    if native is None:
        pytest.skip("sms_accounts_rs.desktop_read_batch native extension not built")

    raw_jsons = [
        json.dumps(
            {
                "access_token": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature_val",
                "refresh_token": "",
                "totp_secret": None,
                "token_count": 7,
                "access_token_present": True,
                "proxy_affinity": {"session_id": "keep-this-sid", "host": "1.2.3.4"},
                "identity_context": {"proxy_affinity": {"session_id": "keep-nested-sid"}},
                "other": {"session_id": "redact-this-sid"},
                "note": "Bearer tok_12345 http://u:p@1.2.3.4:8080 rt_refresh999 BA-1122 sk_live_abc",
                "unicode_note": "状态正常 Bearer secret999 完成 user1:pass1@host.local:8668",
                "items": [{"password": "pw", "cookie_status": "fresh"}, "$int"],
                "$int": "42",
                "big_int": 9007199254740993,
                "flt": 1.25,
            }
        ),
        json.dumps({"metadata": {"version": 2}, "tags": ["a", "b"]}),
        "{truncated_json",
        "null",
        '["Bearer abc", {"api_key": "k1"}]',
    ]

    rust_result = desktop_read._sanitize_raw_json_batch(raw_jsons)
    monkeypatch.setattr(desktop_read, "_NATIVE_DESKTOP_READ_BATCH", None)
    python_result = desktop_read._sanitize_raw_json_batch(raw_jsons)

    assert rust_result == python_result
    assert rust_result[0]["access_token"] == "[REDACTED]"
    assert rust_result[0]["refresh_token"] == ""
    assert rust_result[0]["totp_secret"] is None
    assert rust_result[0]["proxy_affinity"]["session_id"] == "keep-this-sid"
    assert rust_result[0]["identity_context"]["proxy_affinity"]["session_id"] == "keep-nested-sid"
    assert rust_result[0]["other"]["session_id"] == "[REDACTED]"
    assert rust_result[1] == {"metadata": {"version": 2}, "tags": ["a", "b"]}
    assert rust_result[2] == {}


def test_batch_read_session_file_states_parity_and_bom_handling(monkeypatch, tmp_path: Path):
    native = desktop_read._NATIVE_DESKTOP_READ_BATCH
    if native is None:
        pytest.skip("sms_accounts_rs.desktop_read_batch native extension not built")

    jwt_plus = _make_jwt("plus")
    s1 = tmp_path / "s1.json"
    s1.write_text(
        json.dumps(
            {
                "access_token": jwt_plus,
                "oauth_refresh_token": "rt_valid_codex_refresh_token",
                "account_scan": {"token_probe": {"status_code": 401}, "updated_at": 100},
                "quota": {"last_result": {"status_code": 200}, "updated_at": 250},
            }
        ),
        encoding="utf-8-sig",
    )
    s2 = tmp_path / "s2.json"
    s2.write_text(
        json.dumps(
            {
                "access_token": "",
                "refresh_token": "M.C_microsoft_mailbox_token",
                "workspace_scan": {"account_type_after": "team"},
                "account_scan": {"token_probe": {"status": "token_invalid"}, "updated_at": 300},
                "quota": {"last_result": {"status_code": 200}, "updated_at": 300},
            }
        ),
        encoding="utf-8",
    )
    s_bad = tmp_path / "bad.json"
    s_bad.write_text("{broken", encoding="utf-8")
    s_list = tmp_path / "list.json"
    s_list.write_text("[1, 2, 3]", encoding="utf-8")

    paths = [str(s1), str(s2), str(s_bad), str(s_list), str(tmp_path / "missing.json"), ""]

    rust_result = desktop_read._batch_read_session_file_states(paths)
    monkeypatch.setattr(desktop_read, "_NATIVE_DESKTOP_READ_BATCH", None)
    python_result = desktop_read._batch_read_session_file_states(paths)

    assert rust_result == python_result
    assert rust_result[0] == (True, True, "plus", "200")
    assert rust_result[1] == (False, False, "team", "401")
    assert rust_result[2] is None
    assert rust_result[3] is None
    assert rust_result[4] is None
    assert rust_result[5] is None


def test_read_accounts_parity_between_rust_and_python_fallback(monkeypatch, tmp_path: Path):
    native = desktop_read._NATIVE_DESKTOP_READ_BATCH
    if native is None:
        pytest.skip("sms_accounts_rs.desktop_read_batch native extension not built")

    session_file = tmp_path / "session_demo.json"
    session_payload = {
        "email": "demo@example.com",
        "access_token": _make_jwt("plus"),
        "oauth_refresh_token": "rt_demo_token_12345",
        "quota": {"last_result": {"status_code": 200}, "updated_at": 500},
        "identity_context": {"proxy_affinity": {"session_id": "sid42", "host": "1.2.3.4", "port": 8080}},
        "cookie_header": "secret_cookie=1",
        "cpa_import": {"ok": True},
    }
    session_file.write_text(json.dumps(session_payload), encoding="utf-8")

    fake_records = [
        {
            "id": "acc_1",
            "email": "demo@example.com",
            "status": "registered",
            "json_path": str(session_file),
            "raw_json": json.dumps(session_payload),
            "updated_at": 500,
        },
        {
            "id": "acc_2",
            "email": "empty@example.com",
            "status": "pending",
            "json_path": str(tmp_path / "missing.json"),
            "raw_json": "",
            "updated_at": 100,
        },
    ]
    monkeypatch.setattr(desktop_read, "resolve_runtime_config", lambda cfg, workflow="storage": cfg)
    monkeypatch.setattr(desktop_read, "list_account_records", lambda runtime_config=None, **kwargs: fake_records)

    rust_rows = desktop_read.read_accounts(include_session=True)
    rust_warm = desktop_read.read_accounts(include_session=True)

    desktop_read._SESSION_PARSE_CACHE.clear()
    desktop_read._SESSION_SANITIZE_CACHE.clear()
    desktop_read._SESSION_STATE_CACHE.clear()
    monkeypatch.setattr(desktop_read, "_NATIVE_DESKTOP_READ_BATCH", None)
    py_rows = desktop_read.read_accounts(include_session=True)

    assert rust_rows == py_rows == rust_warm
    assert rust_rows[0]["session"]["cookie_header"] == "[REDACTED]"
    assert rust_rows[0]["session"]["identity_context"]["proxy_affinity"]["session_id"] == "sid42"
    assert "quota" not in rust_rows[0]["session"]
    assert rust_rows[0]["account_type"] == "plus"
    assert rust_rows[0]["at_probe_status_code"] == "200"
