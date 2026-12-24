"""Shared account/session seed loading helpers.

This module is the seam between payment adapters and persisted account state.
Callers get a merged session dictionary plus the backing session JSON path; the
details of SQLite row lookup, raw JSON merging, and token extraction stay here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .accounts import get_account_record


def load_account_seed(email: str = "", session_file: str = "") -> tuple[dict[str, Any], str]:
    """Load an account seed from an explicit session file or the SQLite index."""
    if session_file:
        path = Path(session_file)
        return read_json(path), str(path)

    record = get_account_record(email) if email else {}
    json_path = str(record.get("json_path") or "").strip()
    data: dict[str, Any] = {}
    if json_path:
        data = read_json(Path(json_path))

    raw_json = str(record.get("raw_json") or "").strip()
    if raw_json:
        try:
            raw_data = json.loads(raw_json)
            if isinstance(raw_data, dict):
                data = {**raw_data, **data}
        except (json.JSONDecodeError, ValueError, TypeError):
            pass

    if record:
        data.setdefault("email", record.get("email", ""))
        data.setdefault("access_token", record.get("access_token", ""))
        data.setdefault("cookie_header", record.get("cookie_header", ""))
        data.setdefault("oauth_refresh_token", record.get("oauth_refresh_token", ""))
        data.setdefault("refresh_token", record.get("refresh_token", ""))
        data.setdefault("registration_country", record.get("registration_country", ""))
        data.setdefault("batch_id", record.get("batch_id", ""))
        # The inbox credential lives in these columns only: the session JSON's
        # ``mailbox`` block keeps provider/source/purchase id but never the
        # token, so without this a pool account's relogin chain answers
        # ``missing_mailbox`` while the token sits in the row (measured
        # 2026-12-23 on a ReMail-purchased account).
        data.setdefault("mailbox_provider", record.get("mailbox_provider", ""))
        data.setdefault("mailbox_source", record.get("mailbox_source", ""))
        data.setdefault("mailbox_token", record.get("mailbox_token", ""))
    return data, json_path


def read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
        return {}


def extract_access_token(data: dict[str, Any]) -> str:
    """Extract ChatGPT access token from flat or auth-session shaped seed data."""
    token = str(data.get("access_token") or "").strip()
    if token:
        return token
    auth_session_raw: Any = data.get("auth_session")
    auth_session: dict[str, Any] = auth_session_raw if isinstance(auth_session_raw, dict) else {}
    for key in ("accessToken", "access_token"):
        value = auth_session.get(key)
        if isinstance(value, str) and value:
            return value
    session_raw: Any = auth_session.get("session")
    session: dict[str, Any] = session_raw if isinstance(session_raw, dict) else {}
    for key in ("accessToken", "access_token"):
        value = session.get(key)
        if isinstance(value, str) and value:
            return value
    return ""
