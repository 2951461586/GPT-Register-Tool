"""Cross-language single-source lock tests for protocol payment tables.

Guards against duplicated-fact drift across Python, Rust, and C#:
- Stripe zero-decimal currencies across ``protocol_codec.py``,
  ``rust/sms-payment-rs/src/units/protocol_payment/port.rs``, and
  ``SmsWorkbench/Models/ProtocolCardPaymentModels.cs``.
- 25-region billing catalog across ``protocol_codec.BILLING_REGIONS`` and
  C# ``ProtocolCardPaymentCatalog.BillingCountries``.
- Single-source 30-market currency/locale/timezone consistency across
  ``kernel.payment_contract.MARKET_CURRENCY_MAP``,
  ``protocol_codec.BILLING_REGIONS``, ``payment/wire.py::CURRENCY_MAP``, and
  ``payment/checkout_contract.py::COUNTRY_BROWSER_PROFILES``.
"""

from __future__ import annotations

import re
from pathlib import Path

from sms_tool.kernel import payment_contract
from sms_tool.payment import checkout_contract, protocol_codec, wire

ROOT = Path(__file__).resolve().parents[2]
CS_MODELS = ROOT / "SmsWorkbench" / "Models" / "ProtocolCardPaymentModels.cs"
RS_PORT = ROOT / "rust" / "sms-payment-rs" / "src" / "units" / "protocol_payment" / "port.rs"


def _extract_quoted_codes(block: str) -> set[str]:
    return set(re.findall(r'"([A-Z]{3})"', block))


def test_zero_decimal_currencies_match_across_python_rust_and_csharp() -> None:
    py_codes = set(protocol_codec.ZERO_DECIMAL_CURRENCIES)
    assert "IDR" not in py_codes, "Stripe treats IDR as a 2-decimal currency (minor units = sen)"

    rs_text = RS_PORT.read_text(encoding="utf-8")
    rs_match = re.search(r"const ZERO_DECIMAL_CURRENCIES:\s*&\[&str\]\s*=\s*&\[(.*?)\];", rs_text, re.DOTALL)
    assert rs_match, "ZERO_DECIMAL_CURRENCIES missing in rust/sms-payment-rs/src/units/protocol_payment/port.rs"
    rs_codes = _extract_quoted_codes(rs_match.group(1))
    assert rs_codes == py_codes

    cs_text = CS_MODELS.read_text(encoding="utf-8")
    cs_match = re.search(r"ZeroDecimalCurrencies\s*=\s*new\([^)]*\)\s*\{(.*?)\};", cs_text, re.DOTALL)
    assert cs_match, "ZeroDecimalCurrencies missing in ProtocolCardPaymentModels.cs"
    cs_codes = _extract_quoted_codes(cs_match.group(1))
    assert cs_codes == py_codes


def test_checkout_plan_catalog_matches_csharp_price_guard_options() -> None:
    """The plan list the WPF price-guard combo offers is Python's own plan table."""
    cs_text = CS_MODELS.read_text(encoding="utf-8")
    match = re.search(r"CheckoutPlans\s*\{ get; \} =\s*\[(.*?)\];", cs_text, re.DOTALL)
    assert match, "CheckoutPlans missing in ProtocolCardPaymentModels.cs"
    cs_plans = set(re.findall(r'"([a-z_]+)"', match.group(1)))
    assert cs_plans == set(checkout_contract.CHECKOUT_PLAN_NAMES)

    # The dialog's direct-purchase list offers only real plans, and covers all of them.
    vm_text = (ROOT / "SmsWorkbench" / "ViewModels" / "ProtocolCardPaymentViewModel.cs").read_text(encoding="utf-8")
    offered = re.findall(r'new\("([a-z_]+)",\s*(?:true|false),', vm_text)
    assert offered, "CheckoutOptions entries missing in ProtocolCardPaymentViewModel.cs"
    assert set(offered) == set(checkout_contract.CHECKOUT_PLAN_NAMES)


def test_billing_regions_match_csharp_catalog_and_shared_python_tables() -> None:
    cs_text = CS_MODELS.read_text(encoding="utf-8")
    assert "COUNTRY_PROFILES" not in cs_text, "stale symbol reference in ProtocolCardPaymentModels.cs"

    cs_pairs = re.findall(r'new\("([A-Z]{2})",\s*"([A-Z]{2})\s*\(([A-Z]{3})\)"\)', cs_text)
    assert cs_pairs, "BillingCountries entries missing in ProtocolCardPaymentModels.cs"
    cs_by_country = {code: currency for code, label_code, currency in cs_pairs if code == label_code}
    py_by_country = {code: currency for code, _name, currency, _locale, _tz in protocol_codec.BILLING_REGIONS}
    assert cs_by_country == py_by_country

    # wire.CURRENCY_MAP must stay identical to the single-source 30-market table,
    # covering every BILLING_REGIONS and COUNTRY_BROWSER_PROFILES country with zero drift.
    assert dict(payment_contract.MARKET_CURRENCY_MAP) == dict(wire.CURRENCY_MAP)
    assert set(wire.CURRENCY_MAP) == set(checkout_contract.COUNTRY_BROWSER_PROFILES)
    for country, currency in py_by_country.items():
        assert wire.CURRENCY_MAP.get(country) == currency, (
            f"{country}: wire.CURRENCY_MAP != protocol_codec.BILLING_REGIONS"
        )

    # Every BILLING_REGIONS entry must match checkout_contract.COUNTRY_BROWSER_PROFILES.
    for country, _name, _currency, locale, timezone in protocol_codec.BILLING_REGIONS:
        profile = checkout_contract.COUNTRY_BROWSER_PROFILES.get(country)
        assert profile is not None, f"{country} missing from checkout_contract.COUNTRY_BROWSER_PROFILES"
        assert profile.browser_locale == locale
        assert profile.browser_timezone == timezone
