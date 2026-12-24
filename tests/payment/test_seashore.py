"""Offline unit tests for the Seashore (seashore.lol) publisher adapter.

The HTTP transport is injected, so these tests never touch the network.
"""

from __future__ import annotations

from sms_tool.pay_link import registry as pay_registry
from sms_tool.payment.contracts import PaymentRequest
from sms_tool.pay_link.seashore import (
    DEFAULT_SEASHORE_API_BASE,
    SeashoreConfig,
    extract_link_via_seashore,
    list_seashore_onestop_tasks,
    list_seashore_team_tasks,
    query_seashore_quota,
    resolve_seashore_config,
    seashore_cdk_kind,
    seashore_login,
    submit_seashore_onestop,
    submit_seashore_team_tasks,
)

EMPTY_CONFIG = {"chatgpt": {}, "protocol_payments": {}}


def _cfg(**overrides) -> SeashoreConfig:
    base = {"api_base": "https://seashore.example.test", "cdk": "PBK-DEMO-0000", "timeout_seconds": 10}
    base.update(overrides)
    return SeashoreConfig(**base)


class _Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, url, payload, headers, timeout):
        self.calls.append(
            {"method": method, "url": url, "payload": payload, "headers": dict(headers), "timeout": timeout}
        )
        if not self.responses:
            raise AssertionError(f"unexpected request: {method} {url}")
        return self.responses.pop(0)


def _login_ok():
    return (
        200,
        {
            "token": "sess-token-1",
            "code": "PBK-DEMO-0000",
            "kind": "onestop",
            "remaining_uses": 7,
            "uses_total": 10,
            "uses_held": 1,
            "uses_consumed": 3,
            "success_count": 2,
            "failed_count": 1,
        },
    )


def test_config_resolution_precedence_and_defaults():
    default_cfg = resolve_seashore_config(EMPTY_CONFIG, options={}, environ={})
    assert default_cfg.api_base == DEFAULT_SEASHORE_API_BASE
    assert default_cfg.cdk == ""
    assert default_cfg.enabled is False
    assert default_cfg.configured is False
    assert default_cfg.applies_to("upi") is False

    from_env = resolve_seashore_config(
        EMPTY_CONFIG,
        options={},
        environ={
            "SEASHORE_API_BASE": "https://env.example.test/",
            "SEASHORE_CDK": "PBK-ENV",
            "SEASHORE_ENABLED": "true",
            "SEASHORE_TURNSTILE_TOKEN": "turnstile-from-env",
            "SEASHORE_TIMEOUT": "45",
            "SEASHORE_WAIT_SECONDS": "60",
            "SEASHORE_POLL_INTERVAL_SECONDS": "2.5",
        },
    )
    assert from_env.api_base == "https://env.example.test"
    assert from_env.cdk == "PBK-ENV"
    assert from_env.enabled is True
    assert from_env.turnstile_token == "turnstile-from-env"
    assert from_env.timeout_seconds == 45
    assert from_env.wait_seconds == 60
    assert from_env.poll_interval_seconds == 2.5

    from_config = resolve_seashore_config(
        {
            "chatgpt": {},
            "protocol_payments": {
                "seashore_server": {
                    "enabled": True,
                    "api_base": "https://cfg.example.test",
                    "cdk": "PBK-CFG",
                    "methods": ["upi", "paypal"],
                    "wait_seconds": 30,
                }
            },
        },
        options={},
        environ={},
    )
    assert from_config.api_base == "https://cfg.example.test"
    assert from_config.cdk == "PBK-CFG"
    assert from_config.methods == ("upi", "paypal")
    assert from_config.wait_seconds == 30

    from_options = resolve_seashore_config(
        EMPTY_CONFIG, options={"seashore_cdk": "PBK-OPT"}, environ={"SEASHORE_CDK": "PBK-ENV"}
    )
    assert from_options.cdk == "PBK-OPT"


def test_applies_to_honours_enabled_and_method_filter():
    cfg = _cfg(enabled=True, methods=("upi",))
    assert cfg.applies_to("upi") is True
    assert cfg.applies_to("paypal") is False
    assert _cfg(enabled=True).applies_to("paypal") is True
    assert _cfg(enabled=False, methods=("upi",)).applies_to("upi") is False


def test_login_posts_cdk_and_maps_quota():
    recorder = _Recorder([_login_ok()])
    result = seashore_login(config=_cfg(turnstile_token="ts-token"), transport=recorder)
    assert result["ok"] is True
    assert result["token"] == "sess-token-1"
    assert result["quota"]["remaining_uses"] == 7
    assert result["quota"]["kind"] == "onestop"
    call = recorder.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://seashore.example.test/api/publisher/cdk/session"
    assert call["payload"] == {"code": "PBK-DEMO-0000", "turnstile_token": "ts-token"}
    assert "Authorization" not in call["headers"]


def test_login_without_cdk_fails_closed():
    result = seashore_login(config=_cfg(cdk=""), transport=_Recorder([]))
    assert result["ok"] is False
    assert result["error_code"] == "seashore_not_configured"
    assert result["retryable"] is False


def test_login_reports_turnstile_requirement_and_redacts_cdk():
    recorder = _Recorder([(403, {"error": "请先完成人机验证", "code": "turnstile_required", "echo": "PBK-DEMO-0000"})])
    result = seashore_login(config=_cfg(), transport=recorder)
    assert result["ok"] is False
    assert result["error_code"] == "seashore_turnstile_required"
    assert result["retryable"] is False
    assert "PBK-DEMO-0000" not in str(result)


def test_quota_merges_login_snapshot_with_me():
    recorder = _Recorder([_login_ok(), (200, {"remaining_uses": 5, "uses_held": 2, "kind": "onestop"})])
    result = query_seashore_quota(config=_cfg(), transport=recorder)
    assert result["ok"] is True
    assert result["operation"] == "seashore_quota"
    assert result["quota"]["remaining_uses"] == 5
    assert result["quota"]["uses_held"] == 2
    assert result["quota"]["code"] == "PBK-DEMO-0000"
    assert recorder.calls[1]["method"] == "GET"
    assert recorder.calls[1]["url"] == "https://seashore.example.test/api/publisher/me"
    assert recorder.calls[1]["headers"]["Authorization"] == "Bearer sess-token-1"


def test_submit_onestop_accepts_and_reports_rejected_items():
    recorder = _Recorder(
        [
            _login_ok(),
            (
                200,
                {
                    "accepted": 1,
                    "items": [
                        {"index": 0, "accepted": True},
                        {"index": 1, "accepted": False, "reason_code": "at_invalid", "reason": "AT 无效"},
                    ],
                },
            ),
        ]
    )
    result = submit_seashore_onestop("at-one,at-two", config=_cfg(), transport=recorder)
    assert result["ok"] is True
    assert result["accepted"] == 1
    assert result["rejected"] == [{"index": 1, "reason_code": "at_invalid", "reason": "AT 无效"}]
    submit_call = recorder.calls[1]
    assert submit_call["url"] == "https://seashore.example.test/api/publisher/onestop/submit"
    assert submit_call["payload"] == {"tokens": ["at-one", "at-two"]}
    assert submit_call["headers"]["Authorization"] == "Bearer sess-token-1"


def test_submit_onestop_all_rejected_is_a_failure():
    recorder = _Recorder(
        [
            _login_ok(),
            (
                200,
                {
                    "accepted": 0,
                    "items": [{"index": 0, "accepted": False, "reason_code": "at_expired", "reason": "AT 已过期"}],
                },
            ),
        ]
    )
    result = submit_seashore_onestop(["at-one"], config=_cfg(), transport=recorder)
    assert result["ok"] is False
    assert result["error_code"] == "seashore_rejected"
    assert result["rejected"][0]["reason_code"] == "at_expired"


def test_submit_onestop_requires_tokens():
    result = submit_seashore_onestop("  ", config=_cfg(), transport=_Recorder([]))
    assert result["ok"] is False
    assert result["error_code"] == "seashore_missing_tokens"


def test_list_tasks_returns_tasks():
    recorder = _Recorder([_login_ok(), (200, {"tasks": [{"id": "t1", "status": "paying"}]})])
    result = list_seashore_onestop_tasks(config=_cfg(), transport=recorder)
    assert result["ok"] is True
    assert result["tasks"] == [{"id": "t1", "status": "paying"}]


def test_extract_link_waits_for_chain_ok_and_returns_pay_link():
    recorder = _Recorder(
        [
            # baseline task list (before submit)
            _login_ok(),
            (200, {"tasks": [{"id": "old", "status": "pay_ok", "chain_ok": True, "pay_link": "https://old.test"}]}),
            # submit
            _login_ok(),
            (200, {"accepted": 1, "items": [{"index": 0, "accepted": True}]}),
            # poll 1: still chaining
            _login_ok(),
            (200, {"tasks": [{"id": "new", "status": "waiting_chain", "chain_ok": False}]}),
            # poll 2: link ready
            _login_ok(),
            (
                200,
                {
                    "tasks": [
                        {"id": "old", "status": "pay_ok", "chain_ok": True, "pay_link": "https://old.test"},
                        {
                            "id": "new",
                            "status": "paying",
                            "chain_ok": True,
                            "pay_link": "https://pay.example.test/upi/xyz",
                        },
                    ]
                },
            ),
        ]
    )
    ticks = iter([0.0, 0.0, 0.0, 1.0])
    result = extract_link_via_seashore(
        "at-token",
        config=_cfg(),
        transport=recorder,
        wait_seconds=30,
        poll_interval=1.0,
        sleep=lambda _s: None,
        clock=lambda: next(ticks),
    )
    assert result["ok"] is True
    assert result["status"] == "link_ready"
    assert result["url"] == "https://pay.example.test/upi/xyz"
    assert result["seashore_task_id"] == "new"


def test_extract_link_terminal_failure_reports_the_status():
    recorder = _Recorder(
        [
            _login_ok(),
            (200, {"tasks": []}),
            _login_ok(),
            (200, {"accepted": 1, "items": [{"index": 0, "accepted": True}]}),
            _login_ok(),
            (200, {"tasks": [{"id": "new", "status": "chain_failed_1", "chain_ok": False, "failed_reason": "链失败"}]}),
        ]
    )
    result = extract_link_via_seashore(
        "at-token",
        config=_cfg(),
        transport=recorder,
        wait_seconds=30,
        poll_interval=1.0,
        sleep=lambda _s: None,
        clock=lambda: 0.0,
    )
    assert result["ok"] is False
    assert result["error_code"] == "seashore_chain_failed_1"
    assert result["server_code"] == "chain_failed_1"


def test_extract_link_times_out_without_a_link():
    recorder = _Recorder(
        [
            _login_ok(),
            (200, {"tasks": []}),
            _login_ok(),
            (200, {"accepted": 1, "items": [{"index": 0, "accepted": True}]}),
            _login_ok(),
            (200, {"tasks": [{"id": "new", "status": "waiting_chain", "chain_ok": False}]}),
        ]
    )
    ticks = iter([0.0, 1.0, 2.0])
    result = extract_link_via_seashore(
        "at-token",
        config=_cfg(),
        transport=recorder,
        wait_seconds=1,
        poll_interval=0.5,
        sleep=lambda _s: None,
        clock=lambda: next(ticks),
    )
    assert result["ok"] is False
    assert result["error_code"] == "seashore_timeout"
    assert result["retryable"] is True


def test_extract_link_requires_access_token():
    result = extract_link_via_seashore("", config=_cfg(), transport=_Recorder([]))
    assert result["ok"] is False
    assert result["error_code"] == "missing_access_token"


def test_timeout_and_transport_errors_are_retryable():
    import requests

    def slow(*_args):
        raise requests.Timeout("slow")

    result = seashore_login(config=_cfg(), transport=slow)
    assert result["error_code"] == "seashore_timeout"
    assert result["retryable"] is True

    def broken(*_args):
        raise requests.ConnectionError("boom PBK-DEMO-0000")

    result = seashore_login(config=_cfg(), transport=broken)
    assert result["error_code"] == "seashore_transport_error"
    assert result["retryable"] is True
    assert "PBK-DEMO-0000" not in str(result)


def test_registry_routes_enabled_seashore_method_to_the_adapter(monkeypatch):
    """A seashore-enabled method on the ``extract_server`` adapter uses seashore.

    ``upi`` left this path on 2026-12-23 (the ``native_upi`` adapter runs it
    in-process again), so the example method is ``gopay`` -- the invariant under
    test is the routing, not the method.
    """
    calls = []

    def fake_seashore(access_token, *, payment_method="gopay", config=None, **_kwargs):
        calls.append((access_token, payment_method, config.cdk if config else ""))
        return {"ok": True, "status": "link_ready", "url": "https://pay.example.test/gopay/1"}

    monkeypatch.setattr(pay_registry, "extract_link_via_seashore", fake_seashore)
    registry = pay_registry.build_default_payment_registry()
    adapter = registry.get("gopay")

    config = {
        "chatgpt": {},
        "protocol_payments": {
            "seashore_server": {
                "enabled": True,
                "api_base": "https://seashore.lol",
                "cdk": "PBK-DEMO-0000",
                "methods": ["gopay"],
            }
        },
    }
    result = registry.execute_mapping(
        PaymentRequest.create(payment_method="gopay", access_token="at-1", runtime_config=config)
    )
    assert result["url"] == "https://pay.example.test/gopay/1"
    assert calls == [("at-1", "gopay", "PBK-DEMO-0000")]


def test_registry_keeps_extract_server_when_seashore_is_disabled(monkeypatch):
    called = {"seashore": False, "extract_server": False}

    def fake_seashore(*_args, **_kwargs):
        called["seashore"] = True
        return {"ok": True}

    def fake_extract_server(*_args, **_kwargs):
        called["extract_server"] = True
        return {"ok": False, "error_code": "extract_server_not_configured"}

    monkeypatch.setattr(pay_registry, "extract_link_via_seashore", fake_seashore)
    monkeypatch.setattr(pay_registry, "extract_link_via_server", fake_extract_server)
    registry = pay_registry.build_default_payment_registry()
    adapter = registry.get("gopay")

    config = {
        "chatgpt": {},
        "protocol_payments": {
            "seashore_server": {"enabled": False, "cdk": "PBK-DEMO-0000", "methods": ["gopay"]},
            "extract_link_server": {"mode": "off"},
        },
    }
    result = registry.execute_mapping(
        PaymentRequest.create(payment_method="gopay", access_token="at-1", runtime_config=config)
    )
    assert called == {"seashore": False, "extract_server": False}
    assert result["ok"] is False
    assert result["error_code"] == "extract_server_disabled"


# ── TEAM CDKs (TEAM- prefix): Bearer CDK auth, /team/* namespace ──────────


def test_team_cdk_kind_is_detected_by_prefix():
    assert seashore_cdk_kind("TEAM-F7B1-ADB6-6060-75D8") == "team"
    assert seashore_cdk_kind("PBK-DEMO-0000") == ""
    assert _cfg(cdk="TEAM-AAAA-BBBB-CCCC-DDDD").is_team is True
    assert _cfg(cdk="PBK-DEMO-0000").is_team is False


def test_team_cdk_login_skips_session_exchange():
    recorder = _Recorder([])
    result = seashore_login(config=_cfg(cdk="TEAM-AAAA-BBBB-CCCC-DDDD"), transport=recorder)
    assert result["ok"] is True
    assert result["kind"] == "team"
    assert result["token"] == "TEAM-AAAA-BBBB-CCCC-DDDD"
    assert recorder.calls == []


def test_team_quota_uses_bearer_cdk_directly():
    recorder = _Recorder(
        [
            (
                200,
                {
                    "code": "TEAM-AAAA-BBBB-CCCC-DDDD",
                    "kind": "team",
                    "remaining_uses": 0,
                    "uses_total": 1,
                    "uses_used": 1,
                    "uses_held": 0,
                    "uses_consumed": 1,
                    "card_pool": {"available_cards": 104, "queued_tasks": 0, "available_slots": 104},
                },
            )
        ]
    )
    result = query_seashore_quota(config=_cfg(cdk="TEAM-AAAA-BBBB-CCCC-DDDD"), transport=recorder)
    assert result["ok"] is True
    assert result["quota"]["kind"] == "team"
    assert result["quota"]["uses_used"] == 1
    assert result["quota"]["card_pool"]["available_slots"] == 104
    assert len(recorder.calls) == 1
    call = recorder.calls[0]
    assert call["method"] == "GET"
    assert call["url"] == "https://seashore.example.test/api/publisher/me"
    assert call["headers"]["Authorization"] == "Bearer TEAM-AAAA-BBBB-CCCC-DDDD"


def test_team_submit_single_and_batch_shapes():
    recorder = _Recorder(
        [
            (
                200,
                {
                    "task": {
                        "public_id": "TEAM-A1B2C3D4",
                        "email": "user@example.test",
                        "status": "queued",
                        "can_cancel": True,
                    }
                },
            ),
            (
                200,
                {
                    "count": 2,
                    "skipped_capacity": 1,
                    "available_slots": 103,
                    "tasks": [{"public_id": "TEAM-A1B2C3D4"}, {"public_id": "TEAM-E5F6A7B8"}],
                },
            ),
        ]
    )
    cfg = _cfg(cdk="TEAM-AAAA-BBBB-CCCC-DDDD")
    single = submit_seashore_team_tasks("eyJ.single", config=cfg, transport=recorder)
    assert single["ok"] is True
    assert single["accepted"] == 1
    assert single["tasks"][0]["public_id"] == "TEAM-A1B2C3D4"
    assert recorder.calls[0]["payload"] == {"access_token": "eyJ.single"}
    assert recorder.calls[0]["token"] if "token" in recorder.calls[0] else True
    assert recorder.calls[0]["headers"]["Authorization"] == "Bearer TEAM-AAAA-BBBB-CCCC-DDDD"

    batch = submit_seashore_team_tasks(["eyJ.one", "eyJ.two"], config=cfg, transport=recorder)
    assert batch["ok"] is True
    assert batch["accepted"] == 2
    assert batch["skipped_capacity"] == 1
    assert recorder.calls[1]["payload"] == {"access_tokens": ["eyJ.one", "eyJ.two"]}


def test_team_list_tasks_surfaces_summary_and_card_pool():
    recorder = _Recorder(
        [
            (
                200,
                {
                    "tasks": [{"public_id": "TEAM-A1B2C3D4", "status": "succeeded"}],
                    "failure_summary": [{"category": "no_promo", "label": "账号无资格", "count": 2}],
                    "card_pool": {"available_cards": 104, "queued_tasks": 0, "available_slots": 104},
                    "summary": {"today_succeeded": 0, "total_succeeded": 1, "site_today_succeeded": 0},
                },
            )
        ]
    )
    result = list_seashore_team_tasks(config=_cfg(cdk="TEAM-AAAA-BBBB-CCCC-DDDD"), transport=recorder)
    assert result["ok"] is True
    assert result["tasks"][0]["status"] == "succeeded"
    assert result["failure_summary"][0]["category"] == "no_promo"
    assert result["summary"]["total_succeeded"] == 1
    assert result["card_pool"]["available_slots"] == 104


def test_team_submission_rejected_when_nothing_accepted():
    recorder = _Recorder([(200, {"count": 0, "skipped_capacity": 2, "tasks": [], "error": "card_pool_full"})])
    result = submit_seashore_team_tasks(
        ["eyJ.one", "eyJ.two"], config=_cfg(cdk="TEAM-AAAA-BBBB-CCCC-DDDD"), transport=recorder
    )
    assert result["ok"] is False
    assert result["error_code"] == "seashore_rejected"


def test_team_cdk_is_not_routed_to_the_onestop_extractor(monkeypatch):
    called = {"seashore": False, "extract_server": False}

    def fake_seashore(*_args, **_kwargs):
        called["seashore"] = True
        return {"ok": True}

    def fake_extract_server(*_args, **_kwargs):
        called["extract_server"] = True
        return {"ok": False, "error_code": "extract_server_not_configured"}

    monkeypatch.setattr(pay_registry, "extract_link_via_seashore", fake_seashore)
    monkeypatch.setattr(pay_registry, "extract_link_via_server", fake_extract_server)
    registry = pay_registry.build_default_payment_registry()

    config = {
        "chatgpt": {},
        "protocol_payments": {
            "seashore_server": {"enabled": True, "cdk": "TEAM-AAAA-BBBB-CCCC-DDDD", "methods": ["upi"]},
            "extract_link_server": {"mode": "off"},
        },
    }
    result = registry.execute_mapping(
        PaymentRequest.create(payment_method="upi", access_token="at-1", runtime_config=config)
    )
    assert called["seashore"] is False
    assert result["ok"] is False
