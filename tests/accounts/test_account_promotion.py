"""Tests for accounts/check plan + promotion (优惠) parsing and labels."""

import json
from types import SimpleNamespace
from unittest.mock import patch


from sms_tool import cli
from sms_tool.accounts import account_promotion, promotion_batch
from sms_tool.accounts.account_promotion import parse_accounts_check, promotion_status_label
from sms_tool.accounts.account_identity import create_registration_identity
from sms_tool.desktop.read import read_account
from sms_tool.storage import get_account_record, mark_promotion_status, mark_quota_status, upsert_account


def test_parse_plus_trial_eligible():
    body = {
        "accounts": {
            "default": {
                "account": {"plan_type": "free", "account_id": "acc"},
                "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
                "eligible_promo_campaigns": {
                    "plus": {
                        "id": "camp",
                        "metadata": {
                            "discount": {"percentage": 70},
                            "duration": {"num_periods": 1, "period": "month"},
                            "title": "Plus trial",
                        },
                    }
                },
            }
        }
    }
    result = parse_accounts_check(body)
    assert result["ok"] and result["plus_trial_eligible"]
    assert result["current_plan_type"] == "free"
    label = promotion_status_label(result)
    assert "可试用Plus" in label and "70%" in label


def test_parse_paid_subscription():
    body = {
        "accounts": {
            "default": {
                "account": {"plan_type": "plus"},
                "entitlement": {"has_active_subscription": True, "subscription_plan": "chatgptplusplan"},
            }
        }
    }
    result = parse_accounts_check(body)
    assert result["ok"] and result["has_active_subscription"]
    assert "订阅" in promotion_status_label(result) or "Plus" in promotion_status_label(result)


def test_parse_free_without_promo():
    body = {
        "accounts": {"default": {"account": {"plan_type": "free"}, "entitlement": {"has_active_subscription": False}}}
    }
    result = parse_accounts_check(body)
    assert promotion_status_label(result) == "Free·无优惠"


def test_labels_for_failures():
    assert promotion_status_label({"ok": False, "error": "token_invalid"}) == "AT失效"
    assert promotion_status_label({"ok": False, "error": "boom"}) == "检测失败"


def test_promotion_uses_dedicated_health_proxy_with_account_fingerprint_and_device():
    base_proxy = "http://user-region-US-sid-OLD1234-t-5:secret@proxy.example:443"
    registration_proxy = "http://user-region-US-sid-NEW5678-t-5:secret@proxy.example:443"
    health_proxy = "http://promotion.example:8000"
    config = {
        "proxy": {"registration": base_proxy, "pool": [base_proxy]},
        "account_health": {"proxies": {"promotion": [health_proxy]}},
    }
    account = {
        "access_token": "at",
        "chatgpt_account_id": "acc",
        "identity_context": create_registration_identity(
            registration_proxy,
            pool_index=0,
            fingerprint_key="chrome146",
            device_id="device-123",
        ),
    }
    response = SimpleNamespace(
        status_code=200,
        json=lambda: {
            "accounts": {
                "default": {
                    "account": {"plan_type": "free", "account_id": "acc"},
                    "entitlement": {"has_active_subscription": False},
                },
            },
        },
    )

    with (
        patch.object(account_promotion, "CFG", config),
        patch.object(
            account_promotion.curl_requests,
            "get",
            return_value=response,
        ) as get,
    ):
        result = account_promotion.check_account_promotion(
            account,
            proxy="http://127.0.0.1:7897",
        )

    assert result["ok"]
    # Explicit command input is authoritative. Before the proxy decision was
    # centralized, persisted identity made the health pool silently override
    # this operator-selected egress.
    assert get.call_args.kwargs["proxies"]["https"] == "http://127.0.0.1:7897"
    assert get.call_args.kwargs["impersonate"] == "chrome146"
    assert get.call_args.kwargs["headers"]["oai-device-id"] == "device-123"


def test_refresh_promotion_statuses_emits_terminal_event_per_account(monkeypatch):
    events = []
    monkeypatch.setenv("SMSWORKBENCH_EVENTS", "1")
    monkeypatch.setattr("sms_tool.desktop.ipc.emit_event", lambda payload, enabled=None: events.append(payload) or True)
    monkeypatch.setattr("sms_tool.storage.get_account_record", lambda email: {"email": email, "access_token": "at"})
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {"ok": True, "promotion_status": "Free·无优惠"},
    )

    result = promotion_batch.refresh_promotion_statuses(["a@example.com", "b@example.com"], workers=2)

    terminal = [event for event in events if event.get("stage") == "account_completed"]
    assert result["total"] == 2
    assert len(terminal) == 2
    assert {event["account_ref"] for event in terminal} == {"a@example.com", "b@example.com"}
    assert all(event["total"] == 2 for event in terminal)


def test_refresh_promotion_statuses_reports_partial_save_without_losing_probe_success(monkeypatch):
    events = []
    monkeypatch.setattr(
        promotion_batch, "_emit_account_batch_event", lambda *args, **kwargs: events.append((args, kwargs))
    )
    monkeypatch.setattr("sms_tool.storage.get_account_record", lambda email: {"email": email, "access_token": "at"})
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {"ok": True, "promotion_status": "Free·无优惠"},
    )

    result = promotion_batch.refresh_promotion_statuses(["a@example.com"], workers=1)

    assert result["ok"] is False
    assert (result["success"], result["failed"], result["persist_failed"]) == (1, 0, 1)
    assert result["results"][0]["ok"] is True
    assert result["results"][0]["persisted"] is False
    assert next(args[2] for args, _ in events if args[1] == "account_completed") == "failed"
    assert next(args[2] for args, _ in events if args[1] == "batch_completed") == "failed"


def test_refresh_promotion_statuses_rotates_stateless_proxy_after_timeout(monkeypatch):
    monkeypatch.setattr(
        "sms_tool.storage.get_account_record",
        lambda email: {
            "email": email,
            "access_token": "at",
            "raw_json": json.dumps({"access_token": "at"}),
        },
    )
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)
    calls = []

    def probe(account, **kwargs):
        calls.append(kwargs["proxy"])
        if len(calls) == 1:
            return {
                "ok": False,
                "promotion_status": "检测失败",
                "error": "Failed to perform, curl: (28) Connection timed out",
            }
        return {"ok": True, "promotion_status": "Free·无优惠"}

    monkeypatch.setattr(promotion_batch, "check_account_promotion", probe)
    result = promotion_batch.refresh_promotion_statuses(
        ["rotate@example.com"],
        workers=1,
        proxy="http://dead.example:8080",
        proxy_pool="http://dead.example:8080\nhttp://healthy.example:8080",
        timeout=5,
    )

    assert result["success"] == 1
    assert len(calls) == 2
    assert set(calls) == {"http://dead.example:8080", "http://healthy.example:8080"}


def test_refresh_promotion_statuses_rotates_on_curl_56_and_counts_transport_failure(monkeypatch):
    monkeypatch.setattr(
        "sms_tool.storage.get_account_record",
        lambda email: {
            "email": email,
            "access_token": "at",
            "raw_json": json.dumps({"access_token": "at"}),
        },
    )
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)

    # 1. Transient curl: (56) rotates to the next proxy and recovers.
    calls = []

    def recover_probe(account, **kwargs):
        calls.append(kwargs["proxy"])
        if len(calls) == 1:
            return {
                "ok": False,
                "promotion_status": "检测失败",
                "error": "Failed to perform, curl: (56) Proxy CONNECT aborted.",
            }
        return {"ok": True, "promotion_status": "Free·无优惠"}

    monkeypatch.setattr(promotion_batch, "check_account_promotion", recover_probe)
    recovered = promotion_batch.refresh_promotion_statuses(
        ["rotate56@example.com"],
        workers=1,
        proxy="http://dead.example:8080",
        proxy_pool="http://dead.example:8080\nhttp://healthy.example:8080",
        timeout=5,
    )
    assert recovered["success"] == 1
    assert recovered["transport_failed"] == 0
    assert len(calls) == 2

    # 2. When every candidate drops with curl: (56), it is classified as transport_failed.
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: {
            "ok": False,
            "promotion_status": "检测失败",
            "error": "Failed to perform, curl: (56) Proxy CONNECT aborted.",
        },
    )
    failed = promotion_batch.refresh_promotion_statuses(
        ["drop56@example.com"],
        workers=1,
        proxy="http://dead.example:8080",
        proxy_pool="http://dead.example:8080\nhttp://also-dead.example:8080",
        timeout=5,
    )
    assert failed["success"] == 0
    assert failed["transport_failed"] == 1

    # 3. Direct helper coverage: curl 5/35/52/56 are retryable; HTTP status or empty/non-transport errors are not.
    assert promotion_batch._retryable_promotion_transport({"ok": False, "error": "curl: (5) Could not resolve proxy"})
    assert promotion_batch._retryable_promotion_transport({"ok": False, "error": "curl: (35) TLS connect error"})
    assert promotion_batch._retryable_promotion_transport({"ok": False, "error": "curl: (52) Empty reply from server"})
    assert promotion_batch._retryable_promotion_transport({"ok": False, "error": "curl: (56) Proxy CONNECT aborted"})
    assert not promotion_batch._retryable_promotion_transport(
        {"ok": False, "status_code": 403, "error": "proxy_blocked"}
    )
    assert not promotion_batch._retryable_promotion_transport({"ok": False, "error": "no_promotion_proxy_available"})
    assert not promotion_batch._retryable_promotion_transport({"ok": False, "error": "invalid_json"})


def test_parse_missing_accounts():
    assert parse_accounts_check({})["ok"] is False


def _trial_probe(**overrides):
    probe = {
        "ok": True,
        "current_plan_type": "free",
        "has_active_subscription": False,
        "plus_trial_eligible": True,
        "plus_trial_discount_percentage": 100,
        "plus_trial_duration_num_periods": 1,
        "plus_trial_duration_period": "month",
        "promotion_status": "可试用Plus·-100%·×1month",
    }
    probe.update(overrides)
    return probe


def test_trial_label():
    assert promotion_status_label(_trial_probe()) == "可试用Plus·-100%·×1month"


def test_post_registration_promotion_stage_deduplicates_and_counts_trials():
    result = {
        "ok": True,
        "total": 2,
        "success": 2,
        "failed": 0,
        "trial_eligible": 1,
        "results": [
            {"email": "one@example.com", "promotion_status": "可试用Plus", "probe": {"plus_trial_eligible": True}},
            {"email": "two@example.com", "promotion_status": "Free·无优惠", "probe": {"plus_trial_eligible": False}},
        ],
    }
    with patch("sms_tool.accounts.promotion_batch.refresh_promotion_statuses", return_value=result) as refresh:
        report = cli._check_registered_promotions(
            ["ONE@example.com", "one@example.com", "two@example.com"],
            workers=3,
            proxy="http://proxy.example:8080",
            timeout=17,
        )

    assert report["trial_eligible"] == 1
    assert refresh.call_args.kwargs["emails"] == ["one@example.com", "two@example.com"]
    assert refresh.call_args.kwargs["workers"] == 3
    assert refresh.call_args.kwargs["timeout"] == 17


def test_post_registration_promotion_stage_forwards_proxy_pool():
    result = {"ok": True, "total": 0, "success": 0, "failed": 0, "trial_eligible": 0, "results": []}
    with patch("sms_tool.accounts.promotion_batch.refresh_promotion_statuses", return_value=result) as refresh:
        cli._check_registered_promotions(
            ["one@example.com"],
            proxy=None,
            proxy_pool=["http://pool-a:8080", "http://pool-b:8080"],
        )

    assert refresh.call_args.kwargs["proxy_pool"] == ["http://pool-a:8080", "http://pool-b:8080"]


def test_refresh_reports_trial_eligible_for_trial_accounts(monkeypatch):
    monkeypatch.setattr("sms_tool.storage.get_account_record", lambda email: {"email": email, "access_token": "at"})
    monkeypatch.setattr("sms_tool.storage.mark_promotion_status", lambda *args, **kwargs: True)
    monkeypatch.setattr(
        promotion_batch,
        "check_account_promotion",
        lambda account, **kwargs: _trial_probe(),
    )
    result = promotion_batch.refresh_promotion_statuses(["trial@example.com"], workers=1)

    assert result["trial_eligible"] == 1


def test_registration_save_invokes_optional_promotion_stage(tmp_path):
    args = SimpleNamespace(
        registration_batch_id="batch-test",
        buy_remail_mailbox=False,
        remail_service_mode=None,
        check_promotion_after_registration=True,
        import_cpa=False,
        workers=4,
        proxy=None,
        refresh_timeout=20,
    )
    registration = {
        "success": True,
        "email": "new@example.com",
        "access_token": "test-access-token",
    }
    promotion = {"ok": True, "total": 1, "success": 1, "failed": 0, "trial_eligible": 1, "results": []}

    with (
        patch.object(cli, "CFG", {"output": {"filename_pattern": "session_{email}_{timestamp}.json"}}),
        patch.object(cli, "upsert_account", return_value=True),
        patch.object(cli, "database_path", return_value=tmp_path / "accounts.sqlite3"),
        patch("sms_tool.storage.record_registration_audit"),
        patch.object(cli, "_check_registered_promotions", return_value=promotion) as check,
        # Keep the test hermetic: do not enqueue real health-queue jobs for a mock account.
        patch("sms_tool.accounts.account_health_queue.enqueue_post_registration_checks", return_value=[]),
    ):
        report = cli._save_registration_results(
            args,
            [registration],
            effective_count=1,
            base_dir=tmp_path,
            pipeline_started=0,
            mailbox_seconds=0,
            register_seconds=1,
        )

    check.assert_called_once()
    assert check.call_args.args[0] == ["new@example.com"]
    assert {key: report["promotion"][key] for key in ("total", "success", "failed", "trial_eligible")} == {
        key: promotion[key] for key in ("total", "success", "failed", "trial_eligible")
    }


def test_promotion_uses_browser_fetch_when_browser_identity_present():
    """Browser-registered accounts route promotion through the browser context."""
    registration_proxy = "http://proxy.example:8080"
    config = {"proxy": {"registration": registration_proxy, "pool": [registration_proxy]}}
    account = {
        "access_token": "at",
        "chatgpt_account_id": "acc",
        "identity_context": create_registration_identity(
            registration_proxy,
            pool_index=0,
            fingerprint_key="chrome146",
            device_id="device-123",
            account_key="browser@example.com",
            browser_identity={"driver": "playwright", "profile_id": "browser@example.com"},
        ),
    }
    browser_response = {
        "status_code": 200,
        "body": {
            "accounts": {
                "default": {
                    "account": {"plan_type": "free", "account_id": "acc"},
                    "entitlement": {"has_active_subscription": False},
                },
            },
        },
    }

    def fake_browser_fetch(url, *, headers=None, timeout_ms=None):
        return browser_response

    with (
        patch.object(account_promotion, "CFG", config),
        patch.object(
            account_promotion.curl_requests,
            "get",
        ) as curl_get,
    ):
        result = account_promotion.check_account_promotion(
            account,
            proxy="http://127.0.0.1:7897",
            browser_fetch=fake_browser_fetch,
        )

    assert result["ok"]
    assert result["promotion_status"] == "Free·无优惠"
    # curl_cffi must NOT be called when browser_fetch is provided
    curl_get.assert_not_called()


def _browser_identity_account(driver="cloak"):
    registration_proxy = "http://proxy.example:8080"
    return {
        "access_token": "at",
        "chatgpt_account_id": "acc",
        "identity_context": create_registration_identity(
            registration_proxy,
            pool_index=0,
            fingerprint_key="chrome146",
            device_id="device-123",
            account_key="browser@example.com",
            browser_identity={"driver": driver, "profile_id": "browser@example.com"},
        ),
    }, {"proxy": {"registration": registration_proxy, "pool": [registration_proxy]}}


def test_promotion_normalizes_browser_fetch_status_key():
    """Regression: ``fetch_json`` returns ``{"status", "body"}``, not ``{"status_code"}``.

    ``PlaywrightBrowserSession.fetch_json`` — inherited by the anti-detect
    drivers (cloak/roxy/camoucat) — returns the HTTP code under ``status``.
    Reading only ``status_code`` silently degraded every browser-routed probe to
    "HTTP 0", so promotion checks on browser-registered accounts always
    reported HTTP 0 regardless of the real response.  ``account_liveness``
    already normalized this; promotion did not.
    """
    account, config = _browser_identity_account()

    def fake_browser_fetch(url, *, headers=None, timeout_ms=None):
        # The REAL PlaywrightBrowserSession.fetch_json contract.
        return {
            "status": 200,
            "body": {
                "accounts": {
                    "default": {
                        "account": {"plan_type": "free", "account_id": "acc"},
                        "entitlement": {"has_active_subscription": False},
                    },
                },
            },
        }

    with patch.object(account_promotion, "CFG", config):
        result = account_promotion.check_account_promotion(account, proxy=None, browser_fetch=fake_browser_fetch)

    assert result["ok"], result
    assert result["status_code"] == 200
    assert result["promotion_status"] == "Free·无优惠"


def test_promotion_surfaces_real_browser_http_errors_not_zero():
    """A genuine 401 from the browser must surface as AT失效, not HTTP 0."""
    account, config = _browser_identity_account()

    def fake_browser_fetch(url, *, headers=None, timeout_ms=None):
        return {"status": 401, "body": {"error": {"message": "Could not parse your authentication token."}}}

    with patch.object(account_promotion, "CFG", config):
        result = account_promotion.check_account_promotion(account, proxy=None, browser_fetch=fake_browser_fetch)

    assert result["status_code"] == 401
    assert result["promotion_status"] == "AT失效"


def test_promotion_401_stays_in_promotion_namespace(tmp_path):
    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }
    session_path = tmp_path / "session.json"
    session = {
        "email": "promotion-invalid@example.test",
        "access_token": "expired-at",
        "status": "registered",
        "success": True,
    }
    session_path.write_text(json.dumps(session), encoding="utf-8")
    assert upsert_account(session, json_path=str(session_path), runtime_config=config)

    assert mark_promotion_status(
        session["email"],
        "AT失效",
        {"ok": False, "status_code": 401, "error": "token_invalid"},
        runtime_config=config,
    )

    record = get_account_record(session["email"], runtime_config=config)
    assert record["status"] == "registered"
    public = read_account(email=session["email"], runtime_config=config)
    assert public["promotion_status"] == "AT失效"
    assert public.get("at_probe_status_code", "") != "401"


def test_liveness_200_restores_shared_at_status_after_promotion_401(tmp_path):
    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }
    session = {
        "email": "promotion-recovered@example.test",
        "access_token": "at",
        "status": "at_invalid",
        "success": True,
    }
    assert upsert_account(session, runtime_config=config)
    assert mark_quota_status(
        session["email"],
        "可用",
        {"ok": True, "status_code": 200, "status": "active"},
        runtime_config=config,
    )
    record = get_account_record(session["email"], runtime_config=config)
    assert record["status"] == "registered"
    assert record["quota_status"] == "可用"


def test_promotion_explicit_proxy_wins_over_pool():
    config = {
        "account_health": {
            "proxies": {"promotion": ["http://pool:1"]},
        },
    }
    with patch.object(promotion_batch, "CFG", config):
        assert promotion_batch._promotion_proxy_candidates({"email": "a@example.com"}, "http://explicit:3", None) == [
            "http://explicit:3",
            "http://pool:1",
        ]


def test_promotion_desktop_pool_prefix_rotates_instead_of_pinning_session_one():
    """The desktop forwards pool[0] as --proxy next to the full --proxy-pool.

    Regression 2026-12-16: that duplicate was treated as a dedicated explicit
    egress, so every account in a 100-account batch ran ``代理 1/10`` on the same
    sticky session instead of the pool's own per-account rotation. The duplicate
    is dropped once in ``cli_dispatch.drop_pool_member_explicit``.
    """
    from argparse import Namespace

    from sms_tool.commands.cli_dispatch import drop_pool_member_explicit
    from sms_tool.proxy.routing import operation_proxy_candidates

    pool = [f"http://user-{i}:pw@pr.example:7777" for i in range(10)]
    pool_text = "\n".join(pool)
    accounts = [{"email": f"user{n}@example.com"} for n in range(10)]
    args = Namespace(proxy=pool[0], proxy_pool=pool_text)
    drop_pool_member_explicit(args)
    assert args.proxy is None
    with patch.object(promotion_batch, "CFG", {}):
        candidates = [
            promotion_batch._promotion_proxy_candidates(account, args.proxy, pool_text) for account in accounts
        ]
        expected = [
            [
                item.proxy
                for item in operation_proxy_candidates(
                    account,
                    operation="promotion",
                    explicit=None,
                    pool=pool,
                    config={},
                )
            ]
            for account in accounts
        ]
    assert all(sorted(item or "" for item in items) == sorted(pool) for items in candidates)
    assert len({items[0] for items in candidates}) > 1
    assert candidates == expected


def test_promotion_dedicated_explicit_proxy_still_beats_the_forwarded_pool():
    pool = [f"http://user-{i}:pw@pr.example:7777" for i in range(4)]
    with patch.object(promotion_batch, "CFG", {}):
        items = promotion_batch._promotion_proxy_candidates(
            {"email": "a@example.com"}, "http://explicit:3", "\n".join(pool)
        )
    assert items[0] == "http://explicit:3"
    assert sorted(item or "" for item in items[1:]) == sorted(pool)


# ---------------------------------------------------------------------------
# 跨语言机器契约：与 tests/SmsWorkbench.Tests/PromotionStatusContractTests.cs
# 共用 tests/fixtures/promotion_status_cases.json，两侧任一漂移即失败。
# ---------------------------------------------------------------------------

from pathlib import Path as _Path

from sms_tool.accounts.account_promotion import promotion_status_code
from sms_tool.kernel.promotion_states import promotion_marker_is_stale

_PROMOTION_FIXTURE = _Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "promotion_status_cases.json"


def test_promotion_label_and_state_match_shared_contract():
    cases = json.loads(_PROMOTION_FIXTURE.read_text(encoding="utf-8"))["cases"]
    assert cases, "fixture must not be empty"
    for case in cases:
        assert promotion_status_label(case["result"]) == case["label"], case["name"]
        assert promotion_status_code(case["result"]) == case["state"], case["name"]


def test_promotion_state_is_persisted_next_to_the_label(tmp_path):
    import sms_tool.store.markers as markers

    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }
    assert upsert_account({"email": "state@example.test", "success": True}, runtime_config=config)
    assert markers.mark_promotion_status(
        "state@example.test",
        "可试用Plus·-100%·×1month",
        {"ok": True, "promotion_status": "可试用Plus·-100%·×1month", "promotion_state": "trial_eligible"},
        runtime_config=config,
    )
    record = get_account_record("state@example.test", runtime_config=config)
    data = json.loads(record["raw_json"])
    assert data["promotion_state"] == "trial_eligible"
    assert data["promotion"]["state"] == "trial_eligible"


def test_promotion_marker_is_stale_rule_is_single_owned():
    # 401 标记 + 后来 AT 200 ⇒ 标记过期；机器状态优先，旧记录回落到文案。
    assert promotion_marker_is_stale("AT失效", "", "200") is True
    assert promotion_marker_is_stale("", "auth_invalid", 200) is True
    assert promotion_marker_is_stale("AT失效", "", "") is False
    assert promotion_marker_is_stale("AT失效", "", "401") is False
    assert promotion_marker_is_stale("", "probe_failed", "200") is False
    assert promotion_marker_is_stale("Free·无优惠", "free", "200") is False


def test_promotion_marker_survives_a_quota_200_recorded_before_the_401():
    # 2026-12-16: 24 of 25 行的当日 promotion 401 被更早的 quota 200 遮掉，因为旧规则不看时间戳。
    assert (
        promotion_marker_is_stale("", "auth_invalid", "200", promotion_updated_at=2000.0, at_probe_updated_at=1000.0)
        is False
    )
    assert (
        promotion_marker_is_stale("", "auth_invalid", "200", promotion_updated_at=1000.0, at_probe_updated_at=2000.0)
        is True
    )
    # 同一秒时保留更新的证据，不把标记抹掉。
    assert (
        promotion_marker_is_stale("", "auth_invalid", "200", promotion_updated_at=1000.0, at_probe_updated_at=1000.0)
        is False
    )
    # 未存时间的旧记录保持旧规则。
    assert promotion_marker_is_stale("", "auth_invalid", "200") is True


def test_kernel_promotion_states_is_single_owner():
    from sms_tool.kernel import promotion_states as kernel_ps
    from sms_tool.payment import checkout_contract

    assert checkout_contract.TEAM_TRIAL_CAMPAIGN_ID == kernel_ps.TEAM_TRIAL_CAMPAIGN_ID
    assert not (_Path(__file__).resolve().parents[2] / "sms_tool" / "payment" / "promotion_states.py").exists()


def test_markers_strip_credentials_from_sqlite_raw_json_but_keep_session_file(tmp_path):
    import sms_tool.store.markers as markers

    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }
    session_path = tmp_path / "session_secret.json"
    secret_session = {
        "email": "secret-strip@example.test",
        "success": True,
        "status": "registered",
        "access_token": "eyJ.secret.access",
        "session_token": "sess-secret-token",
        "cookie_header": "__Secure-next-auth.session-token=supersecret",
        "password": "PlainPassword!123",
        "totp_secret": "JBSWY3DPEHPK3PXP",
        "response": {"auth_session": {"accessToken": "nested-secret"}, "status": 200},
        "mailbox": {"email": "secret-strip@example.test", "provider": "remail", "password": "mail-secret"},
    }
    session_path.write_text(json.dumps(secret_session), encoding="utf-8")
    assert upsert_account(secret_session, json_path=str(session_path), runtime_config=config)

    assert markers.mark_promotion_status(
        secret_session["email"],
        "可试用Plus·-100%·×1month",
        {"ok": True, "promotion_status": "可试用Plus·-100%·×1month", "promotion_state": "trial_eligible"},
        runtime_config=config,
    )
    assert markers.mark_quota_status(
        secret_session["email"],
        "200",
        {"ok": True, "status_code": 200},
        runtime_config=config,
    )

    record = get_account_record(secret_session["email"], runtime_config=config)
    raw_text = str(record["raw_json"])
    for leaked in (
        "eyJ.secret.access",
        "sess-secret-token",
        "supersecret",
        "PlainPassword!123",
        "JBSWY3DPEHPK3PXP",
        "nested-secret",
        "mail-secret",
    ):
        assert leaked not in raw_text, f"credential leaked into accounts.raw_json: {leaked}"

    on_disk = json.loads(session_path.read_text(encoding="utf-8"))
    assert on_disk["access_token"] == "eyJ.secret.access"
    assert on_disk["totp_secret"] == "JBSWY3DPEHPK3PXP"
    assert on_disk["promotion_state"] == "trial_eligible"


def test_refresh_promotion_statuses_honors_emit_batch_events_and_skip_preflight(tmp_path):
    from sms_tool.accounts import promotion_batch

    config = {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }
    assert upsert_account(
        {"email": "quiet@example.test", "success": True, "access_token": "at-quiet"},
        runtime_config=config,
    )
    emitted: list[tuple] = []
    preflight_calls = {"n": 0}

    def fake_emit(*args, **kwargs):
        emitted.append((args, kwargs))

    def fake_preflight(*_a, **_k):
        preflight_calls["n"] += 1
        return []

    def fake_check(account, **_k):
        return {
            "ok": True,
            "status_code": 200,
            "promotion_status": "Free·无优惠",
            "promotion_state": "free",
        }

    with (
        patch.object(promotion_batch, "CFG", config),
        patch(
            "sms_tool.storage.get_account_record", side_effect=lambda e: get_account_record(e, runtime_config=config)
        ),
        patch(
            "sms_tool.storage.mark_promotion_status",
            side_effect=lambda *a, **kw: mark_promotion_status(*a, runtime_config=config, **kw),
        ),
        patch.object(promotion_batch, "_emit_account_batch_event", side_effect=fake_emit),
        patch.object(promotion_batch, "_preflight_egress", side_effect=fake_preflight),
        patch.object(promotion_batch, "check_account_promotion", side_effect=fake_check),
    ):
        summary = promotion_batch.refresh_promotion_statuses(
            emails=["quiet@example.test"],
            workers=1,
            emit_batch_events=False,
            skip_preflight=True,
        )

    assert summary["total"] == 1
    assert summary["success"] == 1
    assert emitted == []
    assert preflight_calls["n"] == 0


def test_probe_promotion_account_enforces_total_budget_and_clamps_timeout():
    clock = {"t": 0.0}
    seen_timeouts: list[int] = []

    def slow_probe(*args, **kwargs):
        timeout = int(kwargs["timeout"])
        seen_timeouts.append(timeout)
        # Simulate a probe that consumes far more than one candidate's share.
        clock["t"] += 28.0
        return {"ok": False, "status_code": 0, "error": "connect timeout"}

    candidates = ["http://p1:1", "http://p2:1", "http://p3:1", "http://p4:1"]
    with (
        patch.object(promotion_batch, "_promotion_proxy_candidates", return_value=candidates),
        patch.object(promotion_batch, "check_account_promotion", side_effect=slow_probe),
        patch.object(promotion_batch.time, "monotonic", side_effect=lambda: clock["t"]),
        patch.object(promotion_batch.time, "sleep", side_effect=lambda s: clock.__setitem__("t", clock["t"] + s)),
    ):
        probe, _used = promotion_batch._probe_promotion_account(
            {"email": "a@example.com"},
            proxy=None,
            timeout=20,
            proxy_pool=None,
            browser_fetch=None,
            emit_if_enabled=lambda *a, **kw: None,
            total=1,
            email="a@example.com",
        )
    # Budget = 50s for timeout=20: candidate 0 runs 0..28, candidate 1 runs 28..56 (clamped timeout),
    # remaining budget exhausted by t=56 >= 50 so candidates 2 and 3 never start.
    assert probe["status_code"] == 0
    assert len(seen_timeouts) == 2
    assert seen_timeouts[0] == 20
    assert seen_timeouts[1] == 20  # int(50 - 28) = 22 -> min(20, 22) = 20
    assert clock["t"] <= 56.0
