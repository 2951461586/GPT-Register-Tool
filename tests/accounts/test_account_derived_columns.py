"""D10: materialized desktop-read columns stay in sync with ``raw_json``.

The desktop list read (``read_accounts(include_session=False)`` /
``read_accounts_delta``) serves the table's derived fields from columns on
``accounts`` and skips the ``raw_json`` blob. These tests pin the drift contract:

* a write (``upsert_account``) and every probe marker write
  (``mark_promotion_status`` / ``mark_payment_qualification_status`` /
  ``mark_quota_status``) refresh the materialized columns;
* the list read payload equals the detail read (which derives from raw_json);
* adding the columns to an existing database backfills existing rows once.
"""

from __future__ import annotations

import json
import sqlite3

from sms_tool.desktop import read as desktop_read
from sms_tool.kernel.session_derived import DERIVED_COLUMN_NAMES
from sms_tool.storage import (
    mark_payment_qualification_status,
    mark_promotion_status,
    mark_quota_status,
    upsert_account,
)

_DERIVED_PAYLOAD_KEYS = (
    "at_probe_status_code",
    "promotion_status",
    "promotion_state",
    "promotion_display",
    "team_trial_eligible",
    "team_trial_state",
    "payment_qualification_display",
    "payment_qualification_state",
    "imported_status",
    "paypal_amount",
    "identity",
)


def _config(tmp_path) -> dict:
    return {
        "chatgpt": {},
        "storage": {"sqlite_path": str(tmp_path / "accounts.sqlite3")},
        "runtime": {"directory": str(tmp_path)},
    }


def _seed_rich_account(tmp_path, email: str = "drift@example.test") -> str:
    session = {
        "email": email,
        "success": True,
        "status": "registered",
        "access_token": "access-secret",
        "registration_country": "IN",
        "cpa_import": {"ok": True},
        "sub2api_import": {"ok": True},
        "paypal": {"amount_due": "1999", "currency": "usd"},
        "account_scan": {"token_probe": {"status_code": 200}, "updated_at": 1000},
        "identity_context": {
            "version": 1,
            "proxy_affinity": {
                "pool_index": 8,
                "scheme": "http",
                "host": "proxysg.example.test",
                "port": 2000,
                "country": "IN",
                "session_id": "SID-MUST-NOT-LEAK",
            },
            "fingerprint_key": "firefox133",
            "device_id": "device-fixture",
            "auth_session_logging_id": "logging-fixture",
            "unexpected_secret": "future-secret-value",
        },
    }
    session_path = tmp_path / f"session_{email}.json"
    session_path.write_text(json.dumps(session), encoding="utf-8")
    config = _config(tmp_path)
    assert upsert_account(session, json_path=str(session_path), runtime_config=config)
    assert mark_promotion_status(
        email,
        "可试用Plus·-100%",
        {
            "ok": True,
            "promotion_state": "trial_eligible",
            "team_trial_eligible": True,
            "team_trial_state": "ready",
        },
        runtime_config=config,
    )
    assert mark_payment_qualification_status(
        email,
        "可用",
        state="eligible",
        result={"ok": True},
        runtime_config=config,
    )
    return session_path.as_posix()


def test_list_read_matches_detail_read_for_materialized_fields(tmp_path):
    _seed_rich_account(tmp_path)
    config = _config(tmp_path)

    detail = desktop_read.read_account(email="drift@example.test", runtime_config=config)
    rows = desktop_read.read_accounts(config, include_session=False)

    assert len(rows) == 1
    row = rows[0]
    for key in _DERIVED_PAYLOAD_KEYS:
        assert row.get(key) == detail.get(key), key
    assert row["imported_status"] == "已导入CPA/SUB2"
    assert row["paypal_amount"] == "19.99 USD"
    assert row["promotion_status"] == "可试用Plus·-100%"
    assert row["promotion_state"] == "trial_eligible"
    assert row["team_trial_eligible"] is True
    assert row["team_trial_state"] == "ready"
    assert row["payment_qualification_display"] == "可用"
    assert row["payment_qualification_state"] == "eligible"
    assert row["identity"]["proxy_host"] == "proxysg.example.test"
    assert row["identity"]["bound"] is True
    assert "SID-MUST-NOT-LEAK" not in json.dumps(row)


def test_list_read_skips_raw_json_and_never_parses_it(tmp_path, monkeypatch):
    _seed_rich_account(tmp_path)
    config = _config(tmp_path)
    seen: list[bool] = []
    real_list = desktop_read.list_account_records

    def spy_list(runtime_config=None, **kwargs):
        seen.append(kwargs.get("include_raw_json", True))
        return real_list(runtime_config=runtime_config, **kwargs)

    def fail_parse(*args, **kwargs):
        raise AssertionError("list read must not parse raw_json")

    monkeypatch.setattr(desktop_read, "list_account_records", spy_list)
    monkeypatch.setattr(desktop_read, "_parsed_session", fail_parse)
    monkeypatch.setattr(desktop_read, "_extract_desktop_row_bundle_batch", fail_parse)

    rows = desktop_read.read_accounts(config, include_session=False)

    assert seen == [False]
    assert rows[0]["imported_status"] == "已导入CPA/SUB2"
    assert "session" not in rows[0]


def test_promotion_staleness_is_refreshed_by_marker_writes(tmp_path, monkeypatch):
    import types

    import sms_tool.store.markers as markers

    config = _config(tmp_path)
    email = "stale@example.test"
    session_path = tmp_path / f"session_{email}.json"
    session_path.write_text(json.dumps({"email": email, "success": True, "access_token": "at"}), encoding="utf-8")
    assert upsert_account(
        {"email": email, "success": True, "access_token": "at"},
        json_path=str(session_path),
        runtime_config=config,
    )
    monkeypatch.setattr(markers, "time", types.SimpleNamespace(time=lambda: 1000.0))
    assert mark_quota_status(email, "可用", {"ok": True, "status_code": 200}, runtime_config=config)
    monkeypatch.setattr(markers, "time", types.SimpleNamespace(time=lambda: 2000.0))
    assert mark_promotion_status(
        email,
        "AT失效",
        {"ok": False, "promotion_status": "AT失效", "promotion_state": "auth_invalid"},
        runtime_config=config,
    )

    fresh_list = desktop_read.read_accounts(config, include_session=False)[0]
    fresh_detail = desktop_read.read_account(email=email, runtime_config=config)
    assert fresh_list["promotion_status"] == "AT失效"
    assert fresh_list["promotion_status"] == fresh_detail["promotion_status"]
    assert fresh_list["at_probe_status_code"] == "200"

    monkeypatch.setattr(markers, "time", types.SimpleNamespace(time=lambda: 3000.0))
    assert mark_quota_status(email, "可用", {"ok": True, "status_code": 200}, runtime_config=config)
    healed_list = desktop_read.read_accounts(config, include_session=False)[0]
    healed_detail = desktop_read.read_account(email=email, runtime_config=config)
    assert "promotion_status" not in healed_list
    assert "promotion_status" not in healed_detail


def test_adding_derived_columns_backfills_existing_rows(tmp_path):
    config = _config(tmp_path)
    database = tmp_path / "accounts.sqlite3"
    payload = {
        "email": "legacy@example.test",
        "promotion_status": "可试用Plus·-100%",
        "promotion_state": "trial_eligible",
        "payment_qualification": {"status": "可用", "state": "eligible"},
        "cpa_import": {"ok": True},
        "paypal": {"amount_due": "250", "currency": "eur"},
        "quota": {"last_result": {"status_code": 200}, "updated_at": 50},
    }
    # Start from the real schema, insert a raw row, then drop the derived
    # columns to simulate a database created before D10.
    from sms_tool.store import connection

    connection.init_database(runtime_config=config, force=True)
    conn = sqlite3.connect(database)
    try:
        conn.execute(
            "INSERT INTO accounts (email, success, created_at, updated_at, raw_json) VALUES (?, 1, 1, 1, ?)",
            ("legacy@example.test", json.dumps(payload)),
        )
        for name in DERIVED_COLUMN_NAMES:
            conn.execute(f"ALTER TABLE accounts DROP COLUMN {name}")
        conn.commit()
    finally:
        conn.close()

    connection.reset_database_init_cache()
    connection.init_database(runtime_config=config, force=True)

    conn = sqlite3.connect(database)
    conn.row_factory = sqlite3.Row
    try:
        row = dict(conn.execute("SELECT * FROM accounts WHERE email=?", ("legacy@example.test",)).fetchone())
    finally:
        conn.close()

    assert row["promotion_status"] == "可试用Plus·-100%"
    assert row["promotion_state"] == "trial_eligible"
    assert row["payment_qualification_display"] == "可用"
    assert row["payment_qualification_state"] == "eligible"
    assert row["imported_status"] == "已导入CPA"
    assert row["paypal_amount"] == "2.50 EUR"
    assert row["at_probe_status_code"] == "200"
    assert row["team_trial_eligible"] == -1


def test_direct_raw_json_cleanup_script_keeps_materialized_columns_consistent(tmp_path):
    """`repair_stale_probe_markers`-style direct raw_json edit must not create drift."""
    from scripts.repair_stale_probe_markers import strip_stale_probe_fields
    from sms_tool.kernel.session_derived import DERIVED_COLUMN_NAMES, derived_columns

    config = _config(tmp_path)
    database = tmp_path / "accounts.sqlite3"
    session_path = tmp_path / "session_script.json"
    session_path.write_text(
        json.dumps({"email": "script@example.test", "success": True, "access_token": "at"}), encoding="utf-8"
    )
    assert upsert_account(
        {
            "email": "script@example.test",
            "success": True,
            "access_token": "at",
            "account_scan": {"token_probe": {"status_code": 200}, "updated_at": 100},
            "promotion_status": "AT失效",
            "promotion_state": "auth_invalid",
        },
        json_path=str(session_path),
        runtime_config=config,
    )
    conn = sqlite3.connect(database)
    conn.row_factory = sqlite3.Row
    try:
        row = dict(conn.execute("SELECT * FROM accounts WHERE email=?", ("script@example.test",)).fetchone())
        payload = json.loads(row["raw_json"])
        strip_stale_probe_fields(payload)
        conn.execute(
            "UPDATE accounts SET raw_json=? WHERE email=?",
            (json.dumps(payload, ensure_ascii=False, separators=(",", ":")), "script@example.test"),
        )
        conn.commit()
        row = dict(conn.execute("SELECT * FROM accounts WHERE email=?", ("script@example.test",)).fetchone())
    finally:
        conn.close()

    fresh = derived_columns(json.loads(row["raw_json"]))
    for name in DERIVED_COLUMN_NAMES:
        assert row[name] == fresh[name], name
