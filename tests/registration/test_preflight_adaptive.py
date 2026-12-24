"""Adaptive per-host preflight cap, configurable timeout, and remote-browser skip."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from sms_tool.commands.registration import _preflight_limits, preflight_registration_before_mailbox
from sms_tool.config import ConfigError, validate_config
from sms_tool.registration import preflight as preflight_mod


def _ctx(pool, config) -> Any:
    return SimpleNamespace(
        proxy_pool_values=lambda _args: list(pool),
        runtime_config=config,
    )


def _args(**overrides):
    values = {"proxy": None, "proxy_pool": "", "registration_driver": "playwright"}
    values.update(overrides)
    return SimpleNamespace(**values)


def _pool_on_one_gateway(count):
    return [f"http://user-s{idx}:pass@proxy.example:2222" for idx in range(count)]


def test_auto_limit_does_not_skip_untested_candidates_for_any_pool_size():
    assert _preflight_limits({"registration": {"preflight_max_consecutive_failures_per_host": "auto"}}) == (
        "auto",
        180.0,
    )
    # Explicit integers keep the historical cap behaviour unchanged.
    assert _preflight_limits({"registration": {"preflight_max_consecutive_failures_per_host": 2}})[0] == 2

    for size in (4, 10, 25):
        probed: list[str] = []

        def probe(proxy, **_kwargs):
            probed.append(proxy)
            raise RuntimeError("connection_reset")

        config = {"registration": {"preflight_max_consecutive_failures_per_host": "auto"}}
        with (
            patch("sms_tool.registration.orchestrator.registration_network_preflight", side_effect=probe),
            patch("sms_tool.commands.registration.ensure_batch_sentinel_readiness"),
            pytest.raises(RuntimeError, match="^registration_preflight_failed:no_healthy_route:"),
        ):
            preflight_registration_before_mailbox(_args(), _ctx(_pool_on_one_gateway(size), config))
        assert len(probed) == size  # zero untested candidates skipped on one shared gateway


def test_remote_browser302_skips_local_network_preflight_and_keeps_full_pool():
    pool = _pool_on_one_gateway(10)
    args = _args(registration_driver="browser302", proxy_pool="\n".join(pool))
    config = {
        "registration": {
            "driver": "browser302",
            "drivers": {"browser302": {"api_key": "test-api-key"}},
        }
    }
    probe = MagicMock()
    with (
        patch("sms_tool.registration.orchestrator.registration_network_preflight", probe),
        patch("sms_tool.commands.registration.ensure_batch_sentinel_readiness") as sentinel_ready,
    ):
        result = preflight_registration_before_mailbox(args, _ctx(pool, config))

    assert result["ok"] is True and result["skipped"] == "remote_browser_local_preflight"
    probe.assert_not_called()
    sentinel_ready.assert_called_once()  # static readiness still enforced
    assert args.proxy_pool.splitlines() == pool  # lane pool not overwritten by local results


def test_remote_browser302_still_requires_api_key_before_skipping_network_preflight():
    config = {"registration": {"driver": "browser302"}}
    with (
        patch("sms_tool.commands.registration.ensure_batch_sentinel_readiness"),
        pytest.raises(ConfigError, match="browser302_api_key_missing"),
    ):
        preflight_registration_before_mailbox(_args(registration_driver="browser302"), _ctx([], config))


def test_preflight_timeout_seconds_config_overrides_default_and_is_validated(monkeypatch):
    monkeypatch.setattr(preflight_mod, "CFG", {"registration": {"preflight_timeout_seconds": 20}})
    assert preflight_mod._preflight_timeout_seconds() == 20.0
    monkeypatch.setattr(preflight_mod, "CFG", {"registration": {"preflight_timeout_seconds": "bad"}})
    assert preflight_mod._preflight_timeout_seconds() == 8.0

    captured: dict = {}

    def fake_attempt(checks, candidate, timeout=8):
        captured["timeout"] = timeout
        return ({"impersonate": "chrome"}, "")

    monkeypatch.setattr(preflight_mod, "CFG", {"registration": {"preflight_timeout_seconds": 20}})
    with patch.object(preflight_mod, "_run_preflight_attempt", side_effect=fake_attempt):
        preflight_mod.registration_network_preflight(None, proxy_attempts=1, use_cache=False)
    assert captured["timeout"] == 20.0

    chatgpt_cfg = {"auth_base_url": "https://auth.openai.com", "chat_base_url": "https://chatgpt.com"}
    validate_config(
        {
            "chatgpt": chatgpt_cfg,
            "registration": {
                "preflight_timeout_seconds": 20,
                "preflight_max_consecutive_failures_per_host": "auto",
            },
        }
    )
    for bad in (0, -1, True, "ten"):
        with pytest.raises(ConfigError, match="preflight_max_consecutive_failures_per_host"):
            validate_config(
                {
                    "chatgpt": chatgpt_cfg,
                    "registration": {"preflight_max_consecutive_failures_per_host": bad},
                }
            )
