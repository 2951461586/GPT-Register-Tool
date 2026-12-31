"""checkpoints submodule of the former storage.py (mechanical split, bodies unchanged)."""

import json
import time

from ..config import ConfigInput
from ..kernel import secret_envelope

from .connection import _connect, init_database
from .normalize import _normalize_account_email


def _decode_checkpoint_payload(raw: object) -> dict:
    """Both shapes: a ``sealed:v1:`` envelope or the legacy plain JSON."""
    text = str(raw or "")
    if secret_envelope.is_sealed(text):
        try:
            return secret_envelope.open_sealed(text)
        except secret_envelope.SecretEnvelopeError:
            return {}
    try:
        parsed = json.loads(text or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def save_registration_checkpoint(email, state, payload, *, runtime_config: ConfigInput = None):
    """Atomically persist resumable registration state before risky follow-up calls."""
    normalized = _normalize_account_email(email)
    if not normalized:
        return False
    init_database(runtime_config=runtime_config)
    safe_payload = dict(payload or {})
    safe_payload["email"] = normalized
    safe_payload["registration_state"] = str(state or "")
    encoded = json.dumps(safe_payload, ensure_ascii=False, separators=(",", ":"), default=str)
    if secret_envelope.available():
        # Sealed at rest when PyNaCl is present; plain JSON otherwise.
        try:
            encoded = secret_envelope.seal(safe_payload)
        except secret_envelope.SecretEnvelopeError:
            pass
    now = int(time.time())
    conn = _connect(runtime_config=runtime_config)
    try:
        cursor = conn.execute(
            """INSERT INTO registration_checkpoints(email,state,payload_json,updated_at)
               VALUES(?,?,?,?)
               ON CONFLICT(email) DO UPDATE SET state=excluded.state,
               payload_json=excluded.payload_json, updated_at=excluded.updated_at
               WHERE registration_checkpoints.state NOT IN
                   ('at_probe_pending','at_probe_transport_unknown','auth_session_pending')
               OR excluded.state NOT IN ('mailbox_ready','identity_ready','auth_flow')""",
            (normalized, str(state or ""), encoded, now),
        )
        conn.commit()
    finally:
        conn.close()
    return cursor.rowcount > 0


def get_registration_checkpoint(email, *, runtime_config: ConfigInput = None):
    normalized = _normalize_account_email(email)
    if not normalized:
        return {}
    init_database(runtime_config=runtime_config)
    conn = _connect(runtime_config=runtime_config)
    try:
        row = conn.execute("SELECT * FROM registration_checkpoints WHERE email=?", (normalized,)).fetchone()
    finally:
        conn.close()
    if not row:
        return {}
    result = dict(row)
    result["payload"] = _decode_checkpoint_payload(result.get("payload_json"))
    return result


def get_registration_checkpoints(emails, *, runtime_config: ConfigInput = None):
    """Fetch candidate checkpoints in one query, keyed by normalized email."""
    normalized = list(
        dict.fromkeys(value for value in (_normalize_account_email(email) for email in (emails or [])) if value)
    )
    if not normalized:
        return {}
    init_database(runtime_config=runtime_config)
    placeholders = ",".join("?" for _ in normalized)
    conn = _connect(runtime_config=runtime_config)
    try:
        rows = conn.execute(
            f"SELECT * FROM registration_checkpoints WHERE email IN ({placeholders})",
            normalized,
        ).fetchall()
    finally:
        conn.close()
    result = {}
    for raw in rows:
        row = dict(raw)
        row["payload"] = _decode_checkpoint_payload(row.get("payload_json"))
        result[str(row.get("email") or "").strip().casefold()] = row
    return result


def clear_registration_checkpoint(email, *, runtime_config: ConfigInput = None):
    normalized = _normalize_account_email(email)
    if not normalized:
        return False
    init_database(runtime_config=runtime_config)
    conn = _connect(runtime_config=runtime_config)
    try:
        conn.execute("DELETE FROM registration_checkpoints WHERE email=?", (normalized,))
        conn.commit()
    finally:
        conn.close()
    return True


_PRE_CREATE_CHECKPOINT_STATES = ("mailbox_ready", "identity_ready", "auth_flow")
DEFAULT_PRE_CREATE_CHECKPOINT_TTL_SECONDS = 2 * 3600
DEFAULT_POST_CREATE_CHECKPOINT_TTL_SECONDS = 30 * 86400


def prune_stale_registration_checkpoints(
    *,
    pre_create_max_age_seconds: int = DEFAULT_PRE_CREATE_CHECKPOINT_TTL_SECONDS,
    post_create_max_age_seconds: int = DEFAULT_POST_CREATE_CHECKPOINT_TTL_SECONDS,
    now: int = 0,
    runtime_config: ConfigInput = None,
) -> int:
    """Delete expired checkpoints so aborted historical runs do not accumulate forever.

    Pre-create states (``mailbox_ready`` / ``identity_ready`` / ``auth_flow``) are
    non-resumable after a short window and are pruned after ``pre_create_max_age_seconds``
    (default 2 hours); post-create states survive longer (default 30 days) before expiry.
    """
    stamp = int(now or time.time())
    pre_cutoff = stamp - max(60, int(pre_create_max_age_seconds))
    post_cutoff = stamp - max(60, int(post_create_max_age_seconds))
    init_database(runtime_config=runtime_config)
    conn = _connect(runtime_config=runtime_config)
    try:
        placeholders = ",".join("?" for _ in _PRE_CREATE_CHECKPOINT_STATES)
        cursor = conn.execute(
            f"""
            DELETE FROM registration_checkpoints
            WHERE (state IN ({placeholders}) AND updated_at < ?)
               OR (state NOT IN ({placeholders}) AND updated_at < ?)
            """,
            (*_PRE_CREATE_CHECKPOINT_STATES, pre_cutoff, *_PRE_CREATE_CHECKPOINT_STATES, post_cutoff),
        )
        conn.commit()
        return int(cursor.rowcount or 0)
    finally:
        conn.close()
