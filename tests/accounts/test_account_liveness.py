from pathlib import Path
from unittest.mock import patch

from sms_tool.accounts import account_liveness
from sms_tool.accounts.account_identity import create_registration_identity
from sms_tool.transport import auth_headers


ROOT = Path(__file__).resolve().parents[2]


def test_browser302_liveness_http_fallback_pins_windows_chrome_impersonation(monkeypatch):
    from sms_tool.transport.auth_headers import set_auth_fingerprint

    set_auth_fingerprint("firefox155")
    account = {
        "email": "b302@example.com",
        "identity_context": {"browser_identity": {"driver": "browser302"}},
    }
    with account_liveness.browser_fetch_for_account(account) as fetch:
        assert fetch is None
        assert auth_headers.current_auth_fingerprint()["impersonate"] == "chrome152"


def test_probe_uses_saved_access_token_and_account_id():
    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"quota": {"remaining": 3, "limit": 5}}

    with patch.object(account_liveness.curl_requests, "get", return_value=FakeResponse()) as get:
        result = account_liveness.probe_account_liveness(
            {"email": "ok@example.com", "access_token": "at_123", "chatgpt_account_id": "acc_123"},
            proxy="http://proxy.example:8080",
        )

    assert result["ok"]
    assert result["mode"] == "local"
    assert result["quota_status"] == "3/5"
    call = get.call_args
    assert call.args[0] == account_liveness.CODEX_USAGE_URL
    assert call.kwargs["headers"]["Authorization"] == "Bearer at_123"
    assert call.kwargs["headers"]["Chatgpt-Account-Id"] == "acc_123"
    assert call.kwargs["proxies"]["https"] == "http://proxy.example:8080"


def test_liveness_prefers_explicit_proxy_with_account_fingerprint_and_device():
    base_proxy = "http://user-region-US-sid-OLD1234-t-5:secret@proxy.example:443"
    registration_proxy = "http://user-region-US-sid-NEW5678-t-5:secret@proxy.example:443"
    health_proxy = "http://health.example:8000"
    config = {
        "proxy": {"registration": base_proxy, "pool": [base_proxy]},
        "account_health": {"proxies": {"liveness": [health_proxy]}},
    }
    account = {
        "access_token": "at",
        "identity_context": create_registration_identity(
            registration_proxy,
            pool_index=0,
            fingerprint_key="chrome146",
            device_id="device-123",
        ),
    }

    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"quota": {"remaining": 3, "limit": 5}}

    with (
        patch.object(account_liveness, "CFG", config),
        patch.object(
            account_liveness.curl_requests,
            "get",
            return_value=FakeResponse(),
        ) as get,
    ):
        result = account_liveness.probe_account_liveness(
            account,
            proxy="http://127.0.0.1:7897",
        )

    assert result["ok"]
    assert get.call_args.kwargs["proxies"]["https"] == "http://127.0.0.1:7897"
    assert result["proxy_source"] == "explicit"
    assert get.call_args.kwargs["impersonate"] == "chrome146"
    assert get.call_args.kwargs["headers"]["oai-device-id"] == "device-123"
    assert "Chrome/146" in get.call_args.kwargs["headers"]["User-Agent"]


def test_probe_normalizes_provider_host_port_user_password_proxy():
    class FakeResponse:
        status_code = 200
        text = ""

        @staticmethod
        def json():
            return {"quota": {"remaining": 3, "limit": 5}}

    with patch.object(account_liveness.curl_requests, "get", return_value=FakeResponse()) as get:
        result = account_liveness.probe_account_liveness(
            {"email": "ok@example.com", "access_token": "at_123"},
            proxy="http://sg.cliproxy.io:443:user-region-JP:pass",
        )

    assert result["ok"]
    assert get.call_args.kwargs["proxies"]["https"] == "http://user-region-JP:pass@sg.cliproxy.io:443"


def test_probe_redacts_proxy_credentials_from_transport_errors():
    proxy = "http://sg.cliproxy.io:443:user-region-JP:secret"
    normalized = "http://user-region-JP:secret@sg.cliproxy.io:443"
    with patch.object(
        account_liveness.curl_requests,
        "get",
        side_effect=RuntimeError(f"proxy connection failed: {normalized}"),
    ):
        result = account_liveness.probe_account_liveness(
            {"email": "ok@example.com", "access_token": "at_123"},
            proxy=proxy,
        )

    assert not result["ok"]
    assert "secret" not in result["error"]
    assert "http://***:***@sg.cliproxy.io:443" in result["error"]


def test_quota_contract_classifies_only_401_as_invalid_token():
    invalid = account_liveness.quota_result_from_payload(
        {"status_code": 401, "body": {"error": {"message": "unauthorized"}}},
        mode="local",
    )
    inconclusive = account_liveness.quota_result_from_payload(
        {"status_code": 403, "body": {"error": {"message": "cloudflare"}}},
        mode="local",
    )

    assert invalid["status"] == "token_invalid"
    assert inconclusive["status"] == "unknown"
    assert not inconclusive["ok"]


def test_liveness_candidates_drop_the_desktop_pool_prefix_and_rotate_by_offset():
    """Desktop forwards pool[0] as --proxy next to the whole pool.

    Regression 2026-12-16: that duplicate pinned all 25 accounts in a batch to
    sessid-1 and skipped the pool rotation. The duplicate is now dropped once in
    ``cli_dispatch.drop_pool_member_explicit`` so no candidate builder has to
    re-derive it.
    """
    from argparse import Namespace

    from sms_tool.commands.cli_dispatch import drop_pool_member_explicit

    pool = [f"http://sess{i}.example:10000" for i in range(1, 11)]
    account = {"email": "cand@example.com", "access_token": "at"}
    args = Namespace(proxy=pool[0], proxy_pool="\n".join(pool))
    drop_pool_member_explicit(args)
    assert args.proxy is None

    assert account_liveness.liveness_probe_candidates(account, proxy=args.proxy, configured=pool, pool_offset=0) == [
        (pool[0], "operation_pool"),
        (pool[1], "operation_pool"),
        (pool[2], "operation_pool"),
    ]
    assert account_liveness.liveness_probe_candidates(account, proxy=args.proxy, configured=pool, pool_offset=1)[0] == (
        pool[1],
        "operation_pool",
    )
    starts = {
        account_liveness.liveness_probe_candidates(account, proxy=args.proxy, configured=pool, pool_offset=i)[0][0]
        for i in range(10)
    }
    assert len(starts) == 10


def test_drop_pool_member_explicit_keeps_a_dedicated_proxy():
    from argparse import Namespace

    from sms_tool.commands.cli_dispatch import drop_pool_member_explicit

    args = Namespace(proxy="http://dedicated.example:3", proxy_pool="http://pool-a.example:1\nhttp://pool-b.example:2")
    drop_pool_member_explicit(args)
    assert args.proxy == "http://dedicated.example:3"


def test_liveness_candidates_keep_a_dedicated_explicit_proxy_first():
    pool = ["http://pool-a.example:1", "http://pool-b.example:2"]
    account = {"email": "explicit@example.com", "access_token": "at"}

    assert account_liveness.liveness_probe_candidates(account, proxy="http://explicit.example:3", configured=pool) == [
        ("http://explicit.example:3", "explicit"),
        ("http://pool-a.example:1", "operation_pool"),
        ("http://pool-b.example:2", "operation_pool"),
    ]


def test_liveness_candidates_offer_saved_affinity_before_the_rotated_pool():
    pool = ["http://pool-a.example:1", "http://pool-b.example:2"]
    account = {
        "email": "affinity@example.com",
        "access_token": "at",
        "identity_context": {"proxy_affinity": {"host": "pool-b.example", "port": 2}},
    }

    candidates = account_liveness.liveness_probe_candidates(account, proxy=None, configured=pool)

    assert candidates[0] == (None, "registration_affinity")
    assert candidates[1:] == [
        ("http://pool-a.example:1", "operation_pool"),
        ("http://pool-b.example:2", "operation_pool"),
    ]


def test_registration_and_payment_use_the_canonical_liveness_seam():
    assert account_liveness.CODEX_USAGE_URL == "https://chatgpt.com/backend-api/wham/usage"
    for relative in ("sms_tool/registration/orchestrator.py", "sms_tool/payment/auth.py"):
        source = (ROOT / relative).read_text(encoding="utf-8")
        assert "probe_account_liveness" in source
        assert "/backend-api/me" not in source

    offenders = [
        str(path.relative_to(ROOT))
        for path in (ROOT / "services" / "protocol-payment").rglob("*.py")
        if "/backend-api/me" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []


def test_single_row_quota_probe_uses_the_merged_account_payload(monkeypatch):
    """``--quota-usage`` must probe with identity, not just the DB row.

    ``identity_context`` lives only inside ``raw_json``, so reading the bare row
    made this probe run with a default fingerprint, no proxy affinity and no
    browser identity -- i.e. a different identity than the one the account
    registered with, while the batch scan used the bound one. Pinned against the
    command adapter so a future "simplification" back to ``get_account_record``
    fails here.
    """
    from sms_tool.commands import accounts as account_commands

    identity = {
        "fingerprint_key": "chrome136-win10",
        "device_id": "dev-123",
        "proxy_affinity": {"host": "proxy.example", "port": 8080, "country": "US"},
        "browser_identity": {"driver": "camoucat"},
    }
    payload = {
        "email": "single@example.com",
        "access_token": "at_single",
        "identity_context": identity,
    }
    monkeypatch.setattr("sms_tool.storage.get_account_payload", lambda email: dict(payload))
    probed: list[dict] = []

    def fake_probe(account, proxy=None, timeout=None):
        probed.append(account)
        return {
            "ok": True,
            "status": "active",
            "quota_status": "3/5",
            "wham_usage": {},
            "proxy_source": "registration_affinity",
        }

    monkeypatch.setattr(account_liveness, "probe_account_liveness", fake_probe)

    import argparse

    account_commands.quota_usage(
        argparse.Namespace(email="single@example.com", proxy=None, refresh_timeout=10, desktop_ipc=False)
    )

    assert len(probed) == 1
    assert probed[0]["identity_context"] == identity
    assert probed[0]["access_token"] == "at_single"
