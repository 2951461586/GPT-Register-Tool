"""Direct tests for the two Layer-1 leaves that now own duplicated helpers.

``kernel/env_values.py`` is the one owner of env-var coercion (``upi_link/env.py``
and ``payment/upi_identity_store.py`` were two copies), and
``kernel/cookie_header.py`` is the one owner of Cookie-header parsing
(``payment/upi_identity.py``, ``session/builder.py`` and
``session/refresh.py`` each had their own, and the UPI copy only knew the
``__Secure-`` prefix).  The Rust fast paths in ``session/*`` are parity-pinned
separately in ``tests/governance/test_wave9_rust_parity.py``.
"""

from __future__ import annotations

from sms_tool.kernel import cookie_header, env_values


# ── env_values ──────────────────────────────────────────────────────────────


def test_env_flag_answers_default_for_unrecognised_values(monkeypatch) -> None:
    monkeypatch.setenv("X_FLAG", "maybe")
    assert env_values.env_flag("X_FLAG", True) is True
    assert env_values.env_flag("X_FLAG", False) is False


def test_env_flag_reads_truthy_and_falsy_spellings(monkeypatch) -> None:
    for raw in ("1", "TRUE", " yes ", "on", "开启"):
        monkeypatch.setenv("X_FLAG", raw)
        assert env_values.env_flag("X_FLAG") is True, raw
    for raw in ("0", "False", "no", "OFF", "关闭"):
        monkeypatch.setenv("X_FLAG", raw)
        assert env_values.env_flag("X_FLAG", True) is False, raw


def test_env_text_and_numbers_fall_back_and_clamp(monkeypatch) -> None:
    monkeypatch.delenv("X_ANY", raising=False)
    assert env_values.env_text("X_ANY", "d") == "d"
    assert env_values.env_int("X_ANY", 7) == 7
    assert env_values.env_float("X_ANY", 1.5) == 1.5

    monkeypatch.setenv("X_ANY", "  ")
    monkeypatch.setenv("X_NUM", "0")
    assert env_values.env_int("X_NUM", 7, minimum=1) == 1
    monkeypatch.setenv("X_NUM", "not-a-number")
    assert env_values.env_int("X_NUM", 7) == 7
    monkeypatch.setenv("X_FLOAT", "-3.5")
    assert env_values.env_float("X_FLOAT", 2.0, minimum=0.0) == 0.0


# ── cookie_header ───────────────────────────────────────────────────────────


def test_session_token_joins_chunks_in_numeric_order() -> None:
    header = (
        "__Secure-next-auth.session-token.10=TEN; "
        "__Secure-next-auth.session-token.2=TWO; "
        "__Secure-next-auth.session-token.0=ZERO"
    )
    assert cookie_header.session_token_from_cookie(header) == "ZEROTWOTEN"


def test_session_token_prefers_the_first_exact_match_over_chunks() -> None:
    assert cookie_header.session_token_from_cookie("__Secure-next-auth.session-token=direct; cf=1") == "direct"
    assert cookie_header.session_token_from_cookie(
        "next-auth.session-token.0=a; __Secure-next-auth.session-token=win"
    ) == ("win")


def test_session_token_accepts_the_unprefixed_prefix_and_skips_empty_values() -> None:
    assert cookie_header.session_token_from_cookie("next-auth.session-token=dev") == "dev"
    assert cookie_header.session_token_from_cookie("__Secure-next-auth.session-token=; foo=bar") == ""


def test_has_session_cookie_is_presence_only_and_prefixed() -> None:
    assert cookie_header.has_session_cookie("__Secure-next-auth.session-token=x") is True
    assert cookie_header.has_session_cookie("__Secure-next-auth.session-token.0=x") is True
    assert cookie_header.has_session_cookie("__Secure-next-auth.session-token") is False
    assert cookie_header.has_session_cookie("next-auth.session-token=x") is False
    assert cookie_header.has_session_cookie(None) is False


def test_cookie_pairs_accepts_both_shapes_and_with_cookie_replaces_in_place() -> None:
    assert cookie_header.cookie_pairs({"a": 1, "b": "2"}) == [("a", "1"), ("b", "2")]
    assert cookie_header.cookie_pairs("a=1; b=2") == [("a", "1"), ("b", "2")]
    assert cookie_header.cookie_pairs([{"name": "a", "value": "1"}, "b=2"]) == [("a", "1"), ("b", "2")]

    assert cookie_header.with_cookie("a=1; b=2", "a", "9") == "a=9; b=2"
    assert cookie_header.with_cookie("a=1", "c", "3") == "a=1; c=3"
    assert cookie_header.cookie_value("a=1; b=2", "B") == "2"
