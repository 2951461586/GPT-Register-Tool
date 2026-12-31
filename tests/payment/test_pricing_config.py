"""Catalog-price guard: checkout_pricing_config parsing and the quote check."""

from __future__ import annotations

import pytest

from sms_tool.payment.pricing_config import expected_amount_minor, fetch_pricing_config, normalize_pricing_config
from sms_tool.payment.protocol_pay_common import ProtocolPaymentError

_JP_CONFIG = {
    "country_code": "JP",
    "currency_config": {
        "plus": {"month": {"amount": 3000, "tax": "inclusive", "psp_override": {"amount": 2728, "tax": "exclusive"}}},
        "pro": {"month": {"amount": 30000, "tax": "inclusive"}},
    },
}
_US_CONFIG = {"country_code": "US", "currency_config": {"plus": {"month": {"amount": 20, "tax": "exclusive"}}}}


class _Resp:
    def __init__(self, status_code: int = 200, data: object = None) -> None:
        self.status_code = status_code
        self._data = data

    def json(self) -> object:
        if self._data is None:
            raise ValueError("no json")
        return self._data


def test_normalize_keeps_the_psp_override_separate_from_the_displayed_amount():
    rows = normalize_pricing_config("JP", _JP_CONFIG)
    assert rows["plus"]["month"] == {"amount": 3000, "tax": "inclusive", "psp_amount": 2728}
    assert rows["pro"]["month"] == {"amount": 30000, "tax": "inclusive", "psp_amount": None}


def test_expected_amount_prefers_the_psp_override_and_honours_zero_decimal_currencies():
    jp = normalize_pricing_config("JP", _JP_CONFIG)
    # JPY is zero-decimal: 2728 stays 2728 minor units.
    assert expected_amount_minor(jp, "plus", country="JP") == 2728
    # No override -> the displayed amount.
    assert expected_amount_minor(jp, "pro", country="JP") == 30000
    us = normalize_pricing_config("US", _US_CONFIG)
    # USD is 2-decimal: 20 -> 2000 minor units.
    assert expected_amount_minor(us, "plus", country="US") == 2000


def test_expected_amount_is_none_for_an_unknown_plan_or_cycle():
    rows = normalize_pricing_config("JP", _JP_CONFIG)
    assert expected_amount_minor(rows, "team", country="JP") is None
    assert expected_amount_minor(rows, "plus", cycle="year", country="JP") is None
    assert expected_amount_minor({}, "plus", country="JP") is None


def test_fetch_pricing_config_reads_the_anonymous_endpoint():
    seen: list[str] = []

    def get(url, *_args, **_kwargs):
        seen.append(url)
        return _Resp(200, _JP_CONFIG)

    rows = fetch_pricing_config("jp", get_fn=get)
    assert rows["plus"]["month"]["psp_amount"] == 2728
    assert seen[0].endswith("/backend-anon/checkout_pricing_config/configs/JP")


def test_fetch_pricing_config_rejects_a_bad_country_and_reports_http_errors():
    with pytest.raises(ProtocolPaymentError) as exc:
        fetch_pricing_config("JPN", get_fn=lambda *_a, **_k: _Resp(200, {}))
    assert exc.value.error_code == "invalid_country"

    with pytest.raises(ProtocolPaymentError) as exc2:
        fetch_pricing_config("JP", get_fn=lambda *_a, **_k: _Resp(403, {}))
    assert exc2.value.error_code == "pricing_config_http_403"


def test_custom_checkout_quote_guard_stops_on_a_catalog_mismatch():
    from sms_tool.payment.protocol_pay_custom import CustomCheckoutProtocolClient

    # Matching expected amount passes; a different one raises before confirm.
    CustomCheckoutProtocolClient._check_expected_amount({"expected_amount_minor": 2000}, 2000)
    CustomCheckoutProtocolClient._check_expected_amount({}, 2000)
    with pytest.raises(ProtocolPaymentError) as exc:
        CustomCheckoutProtocolClient._check_expected_amount({"expected_amount_minor": 2000}, 1900)
    assert exc.value.error_code == "checkout_amount_mismatch"
