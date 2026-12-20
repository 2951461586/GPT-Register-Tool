"""Module-level constants extracted from the former storage.py (unchanged)."""

import re

# Stamped into SQLite's `PRAGMA user_version` by init_database() (2026-09-02,
# round 6). Before this existed there was no way to tell which schema shape a
# given accounts.sqlite3 was on: schema setup was three CREATE TABLE IF NOT
# EXISTS statements plus an ALTER TABLE loop, applied blindly on every start.
# The stamp does not migrate anything by itself -- it makes "which version is
# this file?" answerable, which is the prerequisite for writing a real
# migration. Bump it whenever EXTRA_COLUMNS or the CREATE TABLE statements
# change shape.
#
# 2 (2026-09-22): added the `environment_ledger` table plus its two partial
#   unique indexes. Purely additive -- `CREATE TABLE IF NOT EXISTS` and
#   `CREATE INDEX IF NOT EXISTS` create it on an existing database, so a v1 file
#   upgrades by being opened. Nothing to backfill.
# 3 (2026-12-20, deep scan D10): materialized the desktop-read derived fields
#   from `raw_json` as columns (promotion / payment qualification / imported
#   status / paypal amount / AT probe code / team trial / identity subset) so
#   the list read can skip the 23 MB blob. Existing rows are backfilled once by
#   `_ensure_extra_columns` when the columns are first added.
SCHEMA_VERSION = 3


EXTRA_COLUMNS = {
    "source": "TEXT DEFAULT ''",
    "register_method": "TEXT DEFAULT 'unknown'",
    "session_type": "TEXT DEFAULT 'unknown'",
    "plan_type": "TEXT DEFAULT 'unknown'",
    "batch_id": "TEXT DEFAULT ''",
    "registration_state": "TEXT DEFAULT ''",
    "registration_country": "TEXT DEFAULT ''",
    "totp_secret": "TEXT DEFAULT ''",
    "twofa_enrolled_at": "INTEGER DEFAULT 0",
    "twofa_enroll_error": "TEXT DEFAULT ''",
    "auth_session_logging_id": "TEXT DEFAULT ''",
    "device_id_generated_at": "INTEGER DEFAULT 0",
    "payment_method": "TEXT DEFAULT 'paypal'",
    "paypal_status": "TEXT DEFAULT ''",
    "paypal_updated_at": "INTEGER DEFAULT 0",
    "paypal_completed_at": "INTEGER DEFAULT 0",
    "refresh_token_status": "TEXT DEFAULT ''",
    "refresh_token_updated_at": "INTEGER DEFAULT 0",
    "oauth_refresh_token": "TEXT DEFAULT ''",
    "workspace_status": "TEXT DEFAULT ''",
    "workspace_id": "TEXT DEFAULT ''",
    "workspace_name": "TEXT DEFAULT ''",
    "workspace_switch_result": "TEXT DEFAULT ''",
    "workspace_updated_at": "INTEGER DEFAULT 0",
    "account_type": "TEXT DEFAULT ''",
    "quota_status": "TEXT DEFAULT ''",
    "terminal_state": "TEXT DEFAULT ''",
    # Materialized desktop-read fields (D10) — derived from raw_json by
    # ``kernel.session_derived.derived_columns`` on every write.
    "promotion_status": "TEXT DEFAULT ''",
    "promotion_state": "TEXT DEFAULT ''",
    "promotion_updated_at": "REAL DEFAULT 0",
    "at_probe_status_code": "TEXT DEFAULT ''",
    "at_probe_updated_at": "REAL DEFAULT 0",
    "payment_qualification_display": "TEXT DEFAULT ''",
    "payment_qualification_state": "TEXT DEFAULT ''",
    "imported_status": "TEXT DEFAULT ''",
    "paypal_amount": "TEXT DEFAULT ''",
    "team_trial_eligible": "INTEGER DEFAULT -1",
    "team_trial_state": "TEXT DEFAULT ''",
    "identity_json": "TEXT DEFAULT ''",
}


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


KNOWN_EMAIL_DOMAINS = (
    "hotmail.com",
    "outlook.com",
    "live.com",
    "msn.com",
    "gmail.com",
)
