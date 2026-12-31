"""Card source port: where one protocol card payment gets its card.

:func:`~.protocol_pay_common.load_card_from_env_or_file` reads a single card from
``--card-file`` / ``GPT_CARD_JSON``. A card-issuing platform instead hands out a
fresh card per attempt (and can cancel or query it afterwards) — the reference
project models that as a ``CardPlatformClient`` port whose unimplemented methods
answer ``CARD_PLATFORM_NOT_CONFIGURED``.

This module is the port. Two implementations ship:

* :class:`FileCardSource` — the existing file/env behaviour, unchanged;
* :class:`CardPlatformSource` — wraps any object shaped like
  :class:`CardPlatformClient` and takes one fresh card per attempt.

No vendor implementation lives here. A caller that has no platform keeps using
the file source, so nothing about the current CLI changes.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol, runtime_checkable

from .protocol_codec import normalize_card
from .protocol_pay_common import ProtocolPaymentError, load_card_from_env_or_file


@runtime_checkable
class CardPlatformClient(Protocol):
    """The methods a card platform must provide (reference ``cardplatform.py``)."""

    def create_card(self) -> dict[str, Any]: ...

    def cancel_card(self, card_id: str) -> dict[str, Any]: ...

    def query_card(self, card_id: str) -> dict[str, Any]: ...

    def account_balance(self) -> dict[str, Any]: ...

    def card_list(self) -> list[dict[str, Any]]: ...

    def card_balance(self, card_id: str) -> dict[str, Any]: ...

    def increase_limit(self, card_id: str, amount: float) -> dict[str, Any]: ...

    def trade_info(self, card_id: str) -> list[dict[str, Any]]: ...


@runtime_checkable
class CardSource(Protocol):
    """One card per payment attempt, already validated."""

    def next_card(self) -> dict[str, str]: ...


class FileCardSource:
    """Read the card from ``card_file`` or ``GPT_CARD_JSON`` (the shipped source)."""

    def __init__(self, card_file: str = "") -> None:
        self.card_file = str(card_file or "")

    def next_card(self) -> dict[str, str]:
        return load_card_from_env_or_file(self.card_file)


class CardPlatformSource:
    """Take one fresh card from a :class:`CardPlatformClient` per attempt.

    ``create_card()`` may return the card fields at the top level or under a
    ``"card"`` key; either way the result is validated by ``normalize_card`` so a
    malformed platform answer fails before the card is ever posted.
    """

    def __init__(self, client: CardPlatformClient) -> None:
        self.client = client

    def next_card(self) -> dict[str, str]:
        created = self.client.create_card()
        payload: Any = created
        if isinstance(created, Mapping) and isinstance(created.get("card"), Mapping):
            payload = created["card"]
        if not isinstance(payload, Mapping) or not str(payload.get("number") or "").strip():
            raise ProtocolPaymentError(
                "card platform returned no card fields",
                error_code="card_platform_empty_card",
                error_stage="card",
            )
        try:
            return normalize_card(payload)
        except ProtocolPaymentError:
            raise
        except (TypeError, ValueError) as exc:
            raise ProtocolPaymentError(
                f"card platform returned an invalid card ({type(exc).__name__})",
                error_code="card_platform_invalid_card",
                error_stage="card",
            ) from exc


def resolve_card_source(card_file: str = "", *, platform: CardPlatformClient | None = None) -> CardSource:
    """Pick the card source: an explicit platform, else the file/env source.

    A platform object that does not implement :class:`CardPlatformClient` is
    rejected here rather than failing halfway through a payment.
    """
    if platform is None:
        return FileCardSource(card_file)
    if not isinstance(platform, CardPlatformClient):
        raise ProtocolPaymentError(
            "configured card platform does not implement CardPlatformClient",
            error_code="CARD_PLATFORM_NOT_CONFIGURED",
            error_stage="card",
        )
    return CardPlatformSource(platform)


__all__ = [
    "CardPlatformClient",
    "CardPlatformSource",
    "CardSource",
    "FileCardSource",
    "resolve_card_source",
]
