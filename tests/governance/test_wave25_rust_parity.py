"""Wave 25 Rust parity: cookie-header-rs, upi-extract-rs and the two cfworker
recipient helpers.

Each case runs the compiled PyO3 path and the pure-Python fallback (the native
handle set to ``None``) and asserts identical results.
"""

from __future__ import annotations

import pytest

from sms_tool.kernel import cookie_header
from sms_tool.providers import cfworker_client
from sms_tool.upi_link import _extract as upi_extract
from sms_tool.upi_link import session as upi_session


def _require(module, handle_name):
    if getattr(module, handle_name, None) is None:
        pytest.skip(f"{module.__name__}.{handle_name} native extension not built")


def test_session_token_from_cookie_matches_python_fallback(monkeypatch):
    _require(cookie_header, "_NATIVE_SESSION_TOKEN")
    native = cookie_header._NATIVE_SESSION_TOKEN
    samples = [
        None,
        "",
        "a=1; b=2",
        "__Secure-next-auth.session-token=abcdef",
        "next-auth.session-token=plain",
        "__Secure-next-auth.session-token.0=part0; __Secure-next-auth.session-token.1=part1",
        "__Secure-next-auth.session-token.1=part1; __Secure-next-auth.session-token.0=part0",
        "__Secure-next-auth.session-token.10=a; __Secure-next-auth.session-token.2=b",
        "__Secure-next-auth.session-token.00=z; __Secure-next-auth.session-token.0=y",
        {"__Secure-next-auth.session-token": "abc"},
        [{"name": "__Secure-next-auth.session-token", "value": "v"}],
        "__Secure-next-auth.session-token.\u00b2=x",
        "__Secure-next-auth.session-token.\u0663=x",
        "__Secure-next-auth.session-token.\u0663\u0664=y",
        "next-auth.session-token.\u0660=a; next-auth.session-token.\u0661=b",
        "__Secure-next-auth.session-token.\uff11\uff12=full",
        "__Secure-next-auth.session-token.\u00bd=x",
        "__Secure-next-auth.session-token.\u0660\u00b2=x",
    ]

    def _run(sample):
        try:
            return ("ok", cookie_header.session_token_from_cookie(sample))
        except Exception as exc:  # both sides must raise the same class
            return ("err", type(exc).__name__)

    for sample in samples:
        monkeypatch.setattr(cookie_header, "_NATIVE_SESSION_TOKEN", native)
        rust = _run(sample)
        monkeypatch.setattr(cookie_header, "_NATIVE_SESSION_TOKEN", None)
        pure = _run(sample)
        assert rust == pure, sample


def test_upi_scrape_page_identity_matches_python_fallback(monkeypatch):
    native = upi_extract._upi_native()
    if native is None:
        pytest.skip("upi-extract-rs native extension not built in this environment")
    samples = [
        "",
        '<html data-build="abc123" data-seq="45"></html>',
        '<div data-build="prod-xyz" data-seq="99"></div>',
        '<script>{"buildNumber": 123456}</script>',
        '"webDeploymentAttestation": "abc.def.ghi"',
        "foo webDeploymentAttestation=abc.def",
        None,
        0,
        {"a": 'data-build="zz"'},
    ]
    rust_out = [upi_session._upi_scrape_page_identity(s) for s in samples]
    monkeypatch.setattr(upi_extract, "_NATIVE_UPI", None)
    py_out = [upi_session._upi_scrape_page_identity(s) for s in samples]
    assert rust_out == py_out


def test_upi_collect_urls_matches_python_fallback(monkeypatch):
    native = upi_extract._upi_native()
    if native is None:
        pytest.skip("upi-extract-rs native extension not built in this environment")
    samples = [
        "",
        "see https://a.example/x), and http://b.example/y.",
        "data:image/png;base64,iVBORw0KGgo=",
        ["https://a.example/1", {"u": "https://c.example/3"}],
        {"a": {"b": ["upi://pay?pa=x&am=1"]}},
        None,
        5,
    ]
    rust_out = [upi_extract._upi_collect_urls(s) for s in samples]
    monkeypatch.setattr(upi_extract, "_NATIVE_UPI", None)
    py_out = [upi_extract._upi_collect_urls(s) for s in samples]
    assert rust_out == py_out


def test_cfworker_recipient_helpers_match_python_fallback(monkeypatch):
    _require(cfworker_client, "_NATIVE_MESSAGE_RECIPIENTS")
    _require(cfworker_client, "_NATIVE_EMAILS_FROM_VALUE")
    recipients_samples = [
        {},
        {"to_address": "user@example.com"},
        {"toRecipients": [{"emailAddress": {"address": "USER@Example.com"}}]},
        {"recipients": ["a@b.io", {"address": "c@d.io"}]},
        {"toRecipients": "a@b.io"},
        {"toRecipients": {"x@example.com": 1}},
        {"toRecipients": [{"emailAddress": {"address": "İstanbul@example.com"}}]},
        "not-a-dict",
        None,
    ]
    email_samples = [
        "user@example.com",
        ["a@b.io", {"email": "c@d.io"}],
        {"emailAddress": {"address": "x@y.io"}, "address": "z@w.io"},
        {"address": 123},
        None,
        "",
    ]
    rust_rcpt = [cfworker_client._message_recipients(s) for s in recipients_samples]
    rust_mail = [cfworker_client._emails_from_value(s) for s in email_samples]
    monkeypatch.setattr(cfworker_client, "_NATIVE_MESSAGE_RECIPIENTS", None)
    monkeypatch.setattr(cfworker_client, "_NATIVE_EMAILS_FROM_VALUE", None)
    py_rcpt = [cfworker_client._message_recipients(s) for s in recipients_samples]
    py_mail = [cfworker_client._emails_from_value(s) for s in email_samples]
    assert rust_rcpt == py_rcpt
    assert rust_mail == py_mail
