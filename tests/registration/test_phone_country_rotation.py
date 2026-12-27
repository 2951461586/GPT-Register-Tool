"""Country-pool rotation, price caps, and timeout/budget controls for phone rental."""

from unittest.mock import Mock, patch
from typing import Any

import pytest

from sms_tool.phone.pool import PhonePool, PhoneSlot
from sms_tool.phone.provider_lifecycle import _prepare_smsbower_for_send
from sms_tool.phone.reuse import complete_phone_verification_with_reuse, create_phone_pool
from sms_tool.phone.smsbower import SmsBowerActivation


def _slot(**over: Any) -> PhoneSlot:
    base: dict[str, Any] = dict(
        phone="",
        provider="smsbower",
        api_key="test-key",
        endpoint="https://sms.example/stubs/handler_api.php",
        service="dr",
    )
    base.update(over)
    return PhoneSlot(**base)


def test_create_phone_pool_reads_country_pool_and_budget_overrides():
    cfg = {
        "source": "smsbower",
        "smsbower": {
            "api_key": "test-key",
            "country": "philippines",
            "countries": "philippines, indonesia, brazil",
            "max_price": "0.1",
            "country_max_prices": {"philippines": "0.06", "indonesia": "0.09"},
            "api_timeout": 45,
            "acquire_max_attempts": 2,
            "acquire_retry_delay_seconds": 0,
            "max_fraud_guard_attempts": 8,
        },
    }
    with patch("sms_tool.phone.reuse._phone_reuse_cfg", return_value=cfg):
        pool = create_phone_pool(max_reuse_count=1)
    slot = pool.phones[0]
    assert slot.target_countries() == ["philippines", "indonesia", "brazil"]
    assert slot.max_price_for_country("philippines") == "0.06"
    assert slot.max_price_for_country("indonesia") == "0.09"
    assert slot.max_price_for_country("brazil") == "0.1"
    assert slot.api_timeout == 45
    assert slot.acquire_max_attempts == 2
    assert slot.acquire_retry_delay_seconds == 0
    assert slot.max_fraud_guard_attempts == 8


def test_acquisition_moves_to_next_country_instead_of_stalling_on_depleted_country():
    slot = _slot(country="philippines", countries=["philippines", "indonesia"], max_price="0.1", acquire_max_attempts=2)
    client = Mock()
    client.get_prices.return_value = []
    client.get_number.side_effect = [
        RuntimeError("getNumber error: NO_NUMBERS"),
        RuntimeError("getNumber error: NO_NUMBERS"),
        SmsBowerActivation("act-id", "+628123456789", "dr", "indonesia", "0.09"),
    ]

    with patch("sms_tool.phone.provider_lifecycle._smsbower_client", return_value=client):
        assert _prepare_smsbower_for_send(slot) is True

    assert client.get_number.call_count == 3
    calls = [c.kwargs for c in client.get_number.call_args_list]
    assert calls[0]["country"] == "philippines"
    assert calls[1]["country"] == "philippines"
    assert calls[2]["country"] == "indonesia"
    # Candidate list survives acquisition: next purchase still has both choices.
    assert slot.target_countries() == ["philippines", "indonesia"]
    assert slot.active_country == "indonesia"


def test_country_provider_ids_are_isolated_between_countries():
    slot = _slot(country="philippines", countries=["philippines", "indonesia"], max_price="0.1", acquire_max_attempts=1)
    client = Mock()
    client.get_prices.return_value = []

    # Pre-populate country 1's provider_ids through the refresh seam.
    with (
        patch("sms_tool.phone.provider_lifecycle._smsbower_client", return_value=client),
        patch(
            "sms_tool.phone.provider_lifecycle._refresh_smsbower_provider_ids",
            side_effect=lambda c, s, country: "101" if country == "philippines" else "202",
        ),
    ):
        client.get_number.side_effect = [
            RuntimeError("NO_NUMBERS"),
            SmsBowerActivation("act-2", "+628123456789", "dr", "indonesia", "0.09"),
        ]
        assert _prepare_smsbower_for_send(slot) is True

    # Country 2's purchase must never receive country 1's provider_ids "101".
    second_call = client.get_number.call_args_list[1].kwargs
    assert second_call["country"] == "indonesia"
    assert second_call["provider_ids"] == "202"


def test_api_timeout_is_passed_to_client_constructor_when_non_default():
    from sms_tool.phone.provider_lifecycle import _smsbower_client

    with patch("sms_tool.phone.provider_lifecycle.SmsBowerClient") as factory:
        _smsbower_client(_slot(api_timeout=45))
    factory.assert_called_once_with(
        api_key="test-key",
        endpoint="https://sms.example/stubs/handler_api.php",
        timeout=45.0,
    )


def test_fraud_guard_retry_cap_stops_infinite_buy_and_cancel_loop():
    slot = _slot(
        phone="+628111111",
        activation_id="act-0",
        max_reuse_count=1,
        number_attempts=1,
        max_fraud_guard_attempts=3,
    )
    pool = PhonePool(phones=[slot])
    counter = {"n": 0}

    def acquire(item):
        counter["n"] += 1
        item.phone = f"+6281000{counter['n']:03d}"
        item.activation_id = f"act-{counter['n']}"
        item.reuse_count = 0
        return True

    client = Mock()
    client.cancel.return_value = True
    with (
        patch("sms_tool.phone.provider_lifecycle._smsbower_client", return_value=client),
        patch("sms_tool.phone.provider_lifecycle._acquire_smsbower_number", side_effect=acquire),
        patch(
            "sms_tool.phone.reuse.send_phone_otp",
            return_value={"ok": False, "status_code": 400, "error_code": "fraud_guard", "body": "fraud_guard"},
        ) as send,
    ):
        result = complete_phone_verification_with_reuse(None, "did", "https://auth.openai.com/add-phone", pool)

    assert result["ok"] is False
    assert "fraud_guard" in result["error"]
    # Capped at exactly 3 attempts (initial + 2 retries), not an infinite loop.
    assert send.call_count == 3


@pytest.mark.parametrize("delay", [0, 1.5, 5])
def test_acquire_retry_delay_override_controls_sleep(delay):
    slot = _slot(country="38", acquire_max_attempts=2, acquire_retry_delay_seconds=delay)
    client = Mock()
    client.get_prices.return_value = []
    client.get_number.side_effect = RuntimeError("NO_NUMBERS")
    with (
        patch("sms_tool.phone.provider_lifecycle._smsbower_client", return_value=client),
        patch("sms_tool.phone.provider_lifecycle.time.sleep") as sleep,
    ):
        assert _prepare_smsbower_for_send(slot) is False
    if delay > 0:
        sleep.assert_called_once_with(delay)
    else:
        sleep.assert_not_called()
