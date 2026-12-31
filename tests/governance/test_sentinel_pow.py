"""Pure-Python Sentinel PoW: hash vectors, difficulty search, token shapes."""

from __future__ import annotations

import pytest

from sms_tool.sentinel.pow import (
    ENFORCEMENT_PREFIX,
    REQUIREMENTS_PREFIX,
    challenge_enforcement_token,
    decode_token,
    difficulty_met,
    encode_config,
    enforcement_token,
    fnv1a_32,
    forge_token,
    requirements_token,
    solve_pow,
)

# Cross-checked against the reference project's pure-Python implementation
# (outlook-register/qualification/sentinel_token.py::fnv1a_32).
_FNV_VECTORS = {"abc": "1cc93dbc", "": "ab3e7c0b"}


def _config() -> list[object]:
    return [
        1920 + 1080,
        "2026-12-31",
        4395630592,
        1,
        "UA",
        "sdk.js",
        None,
        "en-US",
        "en-US,en",
        1,
        "a",
        "b",
        "c",
        12,
        "sid",
        "",
        8,
        1.0,
        0,
        0,
        0,
        0,
        0,
        0,
        1,
    ]


def test_fnv1a_matches_the_reference_vectors():
    for value, expected in _FNV_VECTORS.items():
        assert fnv1a_32(value) == expected


def test_difficulty_met_is_a_prefix_comparison():
    assert difficulty_met("0f123456", "0f") is True
    assert difficulty_met("1a123456", "0f") is False
    assert difficulty_met("anything", "") is True


def test_solve_pow_returns_an_answer_that_satisfies_the_difficulty():
    answer = solve_pow("seed-1", "0f", _config())
    assert answer.endswith("~S")
    encoded = answer[: -len("~S")]
    assert difficulty_met(fnv1a_32("seed-1" + encoded), "0f")


def test_solve_pow_reports_no_answer_when_the_budget_runs_out():
    assert solve_pow("seed", "00000000", _config(), max_attempts=1) == ""


def test_requirements_and_enforcement_tokens_carry_their_own_prefix():
    req = requirements_token(_config(), seed="sid")
    assert req.startswith(REQUIREMENTS_PREFIX)
    prefix, config = decode_token(req)
    assert prefix == REQUIREMENTS_PREFIX and len(config) >= 10

    enf = enforcement_token(_config(), "server-seed", "0f")
    assert enf.startswith(ENFORCEMENT_PREFIX)
    assert decode_token(enf)[0] == ENFORCEMENT_PREFIX

    # No seed/difficulty -> no enforcement token (never an empty proof to send).
    assert enforcement_token(_config(), "", "0f") == ""
    assert enforcement_token(_config(), "seed", "") == ""


def test_decode_token_rejects_anything_that_is_not_a_sentinel_token():
    for bad in ("", "garbage", "gAAAAACnotbase64~S", "gAAAAABe30=~S"):
        with pytest.raises(ValueError):
            decode_token(bad)


def test_encode_config_is_compact_base64_json():
    import base64
    import json

    encoded = encode_config(["a", 1])
    assert json.loads(base64.b64decode(encoded).decode("utf-8")) == ["a", 1]


def _challenge(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "token": "challenge-1",
        "proofofwork": {"required": True, "seed": "server-seed", "difficulty": "0f"},
        "turnstile": {"required": False},
        "so": {"required": False},
    }
    base.update(overrides)
    return base


def test_challenge_enforcement_token_is_gated_by_required_seed_and_difficulty():
    assert challenge_enforcement_token(_challenge(), _config()).startswith(ENFORCEMENT_PREFIX)
    assert (
        challenge_enforcement_token(
            _challenge(proofofwork={"required": False, "seed": "s", "difficulty": "0"}), _config()
        )
        == ""
    )
    assert (
        challenge_enforcement_token(
            _challenge(proofofwork={"required": True, "seed": "", "difficulty": "0"}), _config()
        )
        == ""
    )
    assert (
        challenge_enforcement_token(
            _challenge(proofofwork={"required": True, "seed": "s", "difficulty": ""}), _config()
        )
        == ""
    )


def test_forge_token_assembles_the_complete_token_without_a_vm():
    import json

    token = json.loads(forge_token(_challenge(), _config(), flow="authorize_continue", device_id="did-1"))
    assert token["c"] == "challenge-1"
    assert token["id"] == "did-1"
    assert token["flow"] == "authorize_continue"
    assert token["t"] is None
    prefix, config = decode_token(token["p"])
    assert prefix == ENFORCEMENT_PREFIX
    assert difficulty_met(fnv1a_32("server-seed" + encode_config(config)), "0f")


def test_forge_token_reports_no_proof_when_the_challenge_asks_for_none():
    import json

    challenge = _challenge(proofofwork={"required": False})
    token = json.loads(forge_token(challenge, _config(), flow="chatgpt_checkout", device_id="did-1"))
    assert token["p"] is None and token["t"] is None


def test_forge_token_refuses_a_challenge_that_needs_the_vm():
    for field, value in (
        ("turnstile", {"required": True, "dx": "Z2FybWFnZQ=="}),
        ("so", {"required": True, "collector_dx": "Z2FybWFnZQ=="}),
    ):
        with pytest.raises(ValueError, match="sentinel_forge_needs_vm"):
            forge_token(_challenge(**{field: value}), _config(), flow="authorize_continue", device_id="did-1")


def test_forge_token_rejects_an_incomplete_challenge():
    with pytest.raises(ValueError, match="sentinel_forge_incomplete_challenge"):
        forge_token(_challenge(token=""), _config(), flow="authorize_continue", device_id="did-1")
    with pytest.raises(ValueError, match="sentinel_forge_incomplete_challenge"):
        forge_token(_challenge(), _config(), flow="", device_id="did-1")
