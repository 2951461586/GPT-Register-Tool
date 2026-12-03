"""``sms_tool.kernel.env_loader.secret_or_env`` -- credential slot resolution.

This sits on a trust boundary: three credentials that used to be one reused
string (`cfworker_admin_token`, `cpa_mode.api_token`, `sub2api.password`) are now
each rotatable on their own from the environment. The precedence rule is the
whole contract, and getting it backwards is a silent failure rather than a loud
one -- an exported variable that shadows a corrected config file would keep
sending an already-rotated credential's replacement into the wrong service, and
nothing would report it.

Precedence, highest first:

1. an explicit ``$OTHER_NAME`` indirection pointing at another variable;
2. the slot's own ``env_name``, when set;
3. the literal configured value.

The environment beating the configured literal is deliberate: a rotation must
work by exporting a variable alone. The cost is that a variable left over from an
earlier rotation keeps winning, so the resolver reports the override once (naming
the variable, never the value).
"""

from __future__ import annotations

import pytest

from sms_tool.kernel.env_loader import secret_or_env

ENV_NAME = "GPT_REGISTER_TEST_SLOT"


def test_the_environment_overrides_a_literal(monkeypatch: pytest.MonkeyPatch) -> None:
    """This is what makes a rotation a one-step act.

    If the configured literal won, exporting the variable would silently do
    nothing until someone also edited the shard file -- a rotation that appears
    applied and is not.
    """
    monkeypatch.setenv(ENV_NAME, "from-environment")
    assert secret_or_env("from-config", ENV_NAME) == "from-environment"


def test_literal_is_used_when_no_variable_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """The ordinary path: rotating by editing the shard file still works."""
    monkeypatch.delenv(ENV_NAME, raising=False)
    assert secret_or_env("from-config", ENV_NAME) == "from-config"


def test_empty_value_falls_back_to_the_slot_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(ENV_NAME, "rotated")
    assert secret_or_env("", ENV_NAME) == "rotated"


def test_an_override_is_reported_once_without_the_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stale export must be diagnosable, and must never be echoed.

    Reporting once per process matters because this resolver runs on every
    mailbox and import call, so a per-call notice would become noise and get
    ignored -- the failure mode the whole gate design avoids.
    """
    monkeypatch.setenv(ENV_NAME, "fresh-value")
    name = "GPT_REGISTER_TEST_ONCE"
    monkeypatch.setenv(name, "fresh-value")
    with caplog.at_level("WARNING"):
        for _ in range(3):
            secret_or_env("stale-value", name)
    messages = [record.getMessage() for record in caplog.records if name in record.getMessage()]
    assert len(messages) == 1, f"the override notice must not repeat: {messages}"
    assert "fresh-value" not in messages[0] and "stale-value" not in messages[0]


def test_missing_value_and_missing_variable_resolve_to_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unconfigured stays unconfigured: no placeholder leaks into a request."""
    monkeypatch.delenv(ENV_NAME, raising=False)
    assert secret_or_env(None, ENV_NAME) == ""


def test_explicit_indirection_reads_the_named_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """``$VAR`` is the convention ``sms_tool/phone/config.py`` already uses."""
    monkeypatch.setenv("GPT_REGISTER_TEST_OTHER", "indirect")
    monkeypatch.setenv(ENV_NAME, "slot")
    assert secret_or_env("$GPT_REGISTER_TEST_OTHER", ENV_NAME) == "indirect"


def test_indirection_does_not_fall_back_to_the_slot_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    """A ``$VAR`` naming an unset variable is a configuration error, not a hint.

    Falling back to the slot variable would mask the typo and send whatever the
    slot happened to contain.
    """
    monkeypatch.delenv("GPT_REGISTER_TEST_ABSENT", raising=False)
    monkeypatch.setenv(ENV_NAME, "slot")
    assert secret_or_env("$GPT_REGISTER_TEST_ABSENT", ENV_NAME) == ""


def test_values_are_trimmed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Trailing whitespace in an exported value would break a bearer header."""
    monkeypatch.setenv(ENV_NAME, "  padded  ")
    assert secret_or_env("", ENV_NAME) == "padded"


def test_the_three_rotatable_slots_name_distinct_variables() -> None:
    """One variable per credential -- sharing one is what caused the incident."""
    from sms_tool.importers.cpa import CPA_TOKEN_ENV
    from sms_tool.importers.sub2api import PASSWORD_ENV
    from sms_tool.providers.mailbox_cfworker import ADMIN_TOKEN_ENV

    names = {ADMIN_TOKEN_ENV, CPA_TOKEN_ENV, PASSWORD_ENV}
    assert len(names) == 3, f"the three slots must not share a variable: {sorted(names)}"
    assert all(name.isupper() for name in names)
