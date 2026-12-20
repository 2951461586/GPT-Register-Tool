"""Parity between the native and pure-Python ``parse_mailbox_pool_line`` paths."""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from sms_tool.mailbox import parsers

_LONG_MS = "M.C500_BAY.0.U.-" + "AbCdEf1234" * 10
_LONG_GOOGLE = "1//0g" + "AbCdEfGhIj1234567890" * 3
_LINES = [
    "remail://carol@example.com---svc_tok---ord1---pid1",
    "smailr://dave@example.com---mbx_42",
    "alias@icloud.com----https://alias.example.test/read/tok1----extra----2fa",
    "cfworker://sample@example.test",
    f"gmail://frank@gmail.com----cid----csec----{_LONG_GOOGLE}",
    f"gmail://frank@gmail.com----cid----csec----{_LONG_GOOGLE}----access",
    "gmail://frank@gmail.com----loginpw----app-password",
    f"bob@outlook.com----pw1----pw2----{_LONG_MS}----12345678-1234-1234-1234-123456789abc",
    f"bob@outlook.com----pw----{_LONG_MS}----12345678-1234-1234-1234-123456789abc",
    "bob@outlook.com----pw----shorttok",
    "bob@outlook.com----pw----<YOUR_REFRESH_TOKEN>",
    "bob@outlook.com----pw----aaaa",
    "user@+aliasgmail.com---pw3---shorttok",
    "badline",
    "",
    "  # comment",
]


def _signature(account) -> tuple | None:
    if account is None:
        return None
    return (
        account.email,
        account.password,
        account.login_password,
        account.refresh_token,
        account.access_token,
        account.source,
        account.provider,
        account.order_no,
        account.token,
        account.client_secret,
        account.auth_mode,
        account.sender_name,
        account.purchase_id,
    )


def _run(line: str, source: str | Path, line_no) -> tuple[tuple | None, str]:
    buffer = io.StringIO()
    with redirect_stdout(buffer):
        account = parsers.parse_mailbox_pool_line(line, source, line_no)
    return _signature(account), buffer.getvalue()


def test_native_pool_line_matches_pure_python_for_every_shape(monkeypatch):
    if parsers._NATIVE_PARSE_MAILBOX_POOL_LINE is None:
        pytest.skip("sms_messaging_rs.mailbox_parsers native extension not built")
    for line in _LINES:
        native = _run(line, "pool.txt", 7)
        with monkeypatch.context() as patch:
            patch.setattr(parsers, "_NATIVE_PARSE_MAILBOX_POOL_LINE", None)
            python = _run(line, "pool.txt", 7)
        assert native == python, (line, native, python)


def test_native_pool_line_keeps_path_source_and_negative_line_numbers(monkeypatch):
    if parsers._NATIVE_PARSE_MAILBOX_POOL_LINE is None:
        pytest.skip("sms_messaging_rs.mailbox_parsers native extension not built")
    for source, line_no in ((Path("pool.txt"), 1), ("dir/pool.txt", 0), ("pool.txt", -5)):
        native = _run("badline", source, line_no)
        with monkeypatch.context() as patch:
            patch.setattr(parsers, "_NATIVE_PARSE_MAILBOX_POOL_LINE", None)
            python = _run("badline", source, line_no)
        assert native == python, (source, line_no, native, python)


def test_non_string_arguments_fall_back_to_python(monkeypatch):
    # The native binding takes str/int only; odd caller shapes still parse.
    assert _signature(parsers.parse_mailbox_pool_line(None, "pool.txt", 1)) is None
    assert _signature(parsers.parse_mailbox_pool_line("remail://a@example.com---t---o---p", "pool.txt", 1)) is not None
    account = parsers.parse_mailbox_pool_line(
        "remail://a@example.com---t---o---p",
        "pool.txt",
        "3",  # type: ignore[arg-type]
    )
    assert account is not None and account.provider == "remail"
    json.dumps(_signature(account))
