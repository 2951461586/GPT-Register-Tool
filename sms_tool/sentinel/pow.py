"""Pure-Python Sentinel proof-of-work (the SDK's answer generator, no VM).

The native Sentinel VM runs the real SDK and is the production path. This module
is the arithmetic half on its own: the SDK's answer is

    p = prefix + b64(JSON(config)) + "~S"

where ``config[3]`` is the attempt counter and ``config[9]`` the elapsed
milliseconds, and an attempt is accepted when the FNV-1a-32 (with the murmur3
fmix32 finalizer) hash of ``seed + b64`` compares ``<=`` the difficulty on its
first ``len(difficulty)`` hex characters.

Two prefixes exist: ``gAAAAAC`` for the requirements proof (internal seed,
difficulty ``"0"``, so the first attempt wins) and ``gAAAAAB`` for the
enforcement answer (server seed + difficulty from the challenge's
``proofofwork``). The requirements half is already what
``sentinel.client._requirements_token_python`` emits; this module is the one
owner of both.
"""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

REQUIREMENTS_PREFIX = "gAAAAAC"
ENFORCEMENT_PREFIX = "gAAAAAB"
ANSWER_SUFFIX = "~S"
DEFAULT_MAX_ATTEMPTS = 500_000


def fnv1a_32(value: str) -> str:
    """FNV-1a 32-bit with the murmur3 fmix32 finalizer, as 8 lowercase hex digits."""
    h = 2166136261
    for ch in value:
        h ^= ord(ch)
        h = (h * 16777619) & 0xFFFFFFFF
    h ^= h >> 16
    h = (h * 2246822507) & 0xFFFFFFFF
    h ^= h >> 13
    h = (h * 3266489909) & 0xFFFFFFFF
    h ^= h >> 16
    return f"{h:08x}"


def encode_config(config: Sequence[Any]) -> str:
    """``btoa(JSON.stringify(config))`` — the SDK's compact UTF-8 encoding."""
    body = json.dumps(list(config), ensure_ascii=False, separators=(",", ":"))
    return base64.b64encode(body.encode("utf-8")).decode("ascii")


def difficulty_met(hash_hex: str, difficulty: str) -> bool:
    """The SDK's acceptance test: a lexicographic prefix comparison."""
    target = str(difficulty or "")
    if not target:
        return True
    return hash_hex[: len(target)] <= target


def solve_pow(
    seed: str,
    difficulty: str,
    config: Sequence[Any],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    clock: Callable[[], float] = time.perf_counter,
) -> str:
    """Search for an attempt that satisfies ``difficulty``; returns ``b64 + "~S"``.

    Returns ``""`` when the search budget is exhausted — callers must treat that
    as "no proof", never as an empty proof to send.
    """
    work = list(config)
    if len(work) < 10:
        raise ValueError("sentinel config needs at least 10 slots (attempt at 3, elapsed at 9)")
    start = clock()
    for attempt in range(max(1, int(max_attempts))):
        work[3] = attempt
        work[9] = int(round((clock() - start) * 1000))
        encoded = encode_config(work)
        if difficulty_met(fnv1a_32(str(seed) + encoded), difficulty):
            return encoded + ANSWER_SUFFIX
    return ""


def requirements_token(config: Sequence[Any], seed: str = "") -> str:
    """The ``gAAAAAC`` requirements proof (difficulty ``"0"`` — first attempt wins)."""
    answer = solve_pow(str(seed or "0"), "0", config)
    return f"{REQUIREMENTS_PREFIX}{answer}" if answer else ""


def enforcement_token(config: Sequence[Any], seed: str, difficulty: str) -> str:
    """The ``gAAAAAB`` enforcement answer for a server seed + difficulty."""
    if not seed or not difficulty:
        return ""
    answer = solve_pow(str(seed), str(difficulty), config)
    return f"{ENFORCEMENT_PREFIX}{answer}" if answer else ""


def _truthy(value: Any) -> bool:
    """JavaScript truthiness for the challenge flags (``required``)."""
    if value is None or isinstance(value, bool):
        return bool(value)
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, (str, list, tuple, dict)):
        return bool(value)
    return True


def challenge_enforcement_token(challenge: Mapping[str, Any], config: Sequence[Any]) -> str:
    """The ``gAAAAAB`` answer for a server challenge, or ``""`` when not asked for.

    Mirrors the SDK: ``proofofwork.required`` gates the proof, and a challenge
    with no seed / difficulty yields no token (never an empty proof to send).
    """
    pow_data = challenge.get("proofofwork") if isinstance(challenge, Mapping) else None
    if not isinstance(pow_data, Mapping) or not _truthy(pow_data.get("required")):
        return ""
    return enforcement_token(config, str(pow_data.get("seed") or ""), str(pow_data.get("difficulty") or ""))


def forge_token(
    challenge: Mapping[str, Any],
    config: Sequence[Any],
    *,
    flow: str,
    device_id: str,
) -> str:
    """Assemble the complete SDK token ``{p,t,c,id,flow}`` in pure Python.

    ``t`` (Turnstile ``dx``) and ``so`` (Session Observer) are VM programs, so a
    challenge that requires either raises ``ValueError`` -- the caller keeps the
    native failure instead of sending a token the SDK would not have produced.
    """
    data = challenge if isinstance(challenge, Mapping) else {}
    c_value = str(data.get("token") or "").strip()
    flow = str(flow or "").strip()
    device_id = str(device_id or "").strip()
    if not flow or not device_id or not c_value:
        raise ValueError("sentinel_forge_incomplete_challenge")
    turnstile = data.get("turnstile")
    if isinstance(turnstile, Mapping) and _truthy(turnstile.get("required")):
        raise ValueError("sentinel_forge_needs_vm:turnstile")
    so_info = data.get("so")
    if isinstance(so_info, Mapping) and _truthy(so_info.get("required")):
        raise ValueError("sentinel_forge_needs_vm:so")
    proof = challenge_enforcement_token(data, config)
    payload = {
        "p": proof or None,
        "t": None,
        "c": c_value,
        "id": device_id,
        "flow": flow,
    }
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def decode_token(token: str) -> tuple[str, list[Any]]:
    """Split a ``gAAAAA?_<b64>~S`` token into ``(prefix, config)``.

    Raises ``ValueError`` for anything that is not one of the two shapes, so a
    probe can tell "not a sentinel token" from "a token with a bad config".
    """
    text = str(token or "")
    for prefix in (REQUIREMENTS_PREFIX, ENFORCEMENT_PREFIX):
        if text.startswith(prefix) and text.endswith(ANSWER_SUFFIX):
            raw = text[len(prefix) : -len(ANSWER_SUFFIX)]
            try:
                parsed = json.loads(base64.b64decode(raw, validate=True).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise ValueError("sentinel token payload is not base64 JSON") from exc
            if not isinstance(parsed, list):
                raise ValueError("sentinel token payload is not a list")
            return prefix, parsed
    raise ValueError("not a sentinel requirements/enforcement token")


__all__ = [
    "ANSWER_SUFFIX",
    "DEFAULT_MAX_ATTEMPTS",
    "ENFORCEMENT_PREFIX",
    "REQUIREMENTS_PREFIX",
    "challenge_enforcement_token",
    "decode_token",
    "difficulty_met",
    "encode_config",
    "enforcement_token",
    "fnv1a_32",
    "forge_token",
    "requirements_token",
    "solve_pow",
]
