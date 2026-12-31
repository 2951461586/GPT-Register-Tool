"""Card source port: file/env source unchanged, platform port validated."""

from __future__ import annotations

import pytest

from sms_tool.payment.card_source import (
    CardPlatformSource,
    FileCardSource,
    resolve_card_source,
)
from sms_tool.payment.protocol_pay_common import ProtocolPaymentError

_CARD = {"number": "4242424242424242", "exp_month": "12", "exp_year": "2030", "cvc": "123"}


class _Platform:
    """Minimal CardPlatformClient-shaped stub."""

    def __init__(self, created: object) -> None:
        self._created = created

    def create_card(self) -> dict:
        return self._created if isinstance(self._created, dict) else {}

    def cancel_card(self, card_id: str) -> dict:
        return {}

    def query_card(self, card_id: str) -> dict:
        return {}

    def account_balance(self) -> dict:
        return {}

    def card_list(self) -> list:
        return []

    def card_balance(self, card_id: str) -> dict:
        return {}

    def increase_limit(self, card_id: str, amount: float) -> dict:
        return {}

    def trade_info(self, card_id: str) -> list:
        return []


def test_file_source_reads_the_env_card_when_no_file_is_given(monkeypatch):
    import json

    monkeypatch.setenv("GPT_CARD_JSON", json.dumps(_CARD))
    assert FileCardSource("").next_card()["number"] == "4242424242424242"


def test_platform_source_accepts_flat_and_nested_card_payloads():
    flat = CardPlatformSource(_Platform(dict(_CARD))).next_card()
    nested = CardPlatformSource(_Platform({"card": dict(_CARD), "card_id": "c1"})).next_card()
    assert flat["cvc"] == "123" and nested["number"] == "4242424242424242"


def test_platform_source_rejects_an_empty_or_invalid_card():
    with pytest.raises(ProtocolPaymentError) as exc:
        CardPlatformSource(_Platform({})).next_card()
    assert exc.value.error_code == "card_platform_empty_card"

    with pytest.raises(ProtocolPaymentError) as exc2:
        CardPlatformSource(_Platform({"number": "not-a-card"})).next_card()
    assert exc2.value.error_code in {"card_platform_invalid_card", "invalid_card"}


def test_resolve_card_source_defaults_to_the_file_source_and_validates_a_platform():
    assert isinstance(resolve_card_source("cards.json"), FileCardSource)
    assert isinstance(resolve_card_source("", platform=_Platform(dict(_CARD))), CardPlatformSource)

    class _NotAPlatform:
        pass

    with pytest.raises(ProtocolPaymentError) as exc:
        resolve_card_source("", platform=_NotAPlatform())  # type: ignore[arg-type]
    assert exc.value.error_code == "CARD_PLATFORM_NOT_CONFIGURED"
