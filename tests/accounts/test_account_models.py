import json

from sms_tool.accounts.account_models import AccountSessionModel
from sms_tool.accounts.account_identity import create_registration_identity
from sms_tool import storage
from sms_tool.store import connection as store_connection


def test_account_session_model_hides_credentials_and_emits_safe_snapshot():
    model = AccountSessionModel.from_value(
        {
            "email": "typed@example.com",
            "success": True,
            "source": "register",
            "register_method": "email",
            "session_type": "oauth",
            "plan_type": "plus",
            "access_token": "eyJsecret.payload.signature",
            "oauth_refresh_token": "rt_secret",
            "totp_secret": "TOTPSECRET",
            "mailbox": {"provider": "remail", "token": "mail-secret"},
            "paypal": {"ok": True, "url": "https://pay.example/?ba_token=BA-secret", "card_last4": "4242"},
        }
    )

    assert "rt_secret" not in repr(model)
    assert not hasattr(model, "payload")
    assert not hasattr(model, "payload")
    snapshot = json.dumps(model.safe_snapshot())
    assert "rt_secret" not in snapshot
    assert "BA-secret" not in snapshot
    assert "4242" not in snapshot
    assert model.source == "register"
    assert model.register_method == "email"
    assert model.session_type == "oauth"
    assert model.plan_type == "plus"


def test_storage_accepts_typed_model_and_raw_json_is_token_free(tmp_path, monkeypatch):
    database = tmp_path / "accounts.sqlite3"
    store_connection.set_database_path_provider(lambda runtime_config=None: database)
    model = AccountSessionModel.from_value(
        {
            "email": "typed-storage@example.com",
            "success": True,
            "source": "import",
            "register_method": "apple",
            "session_type": "at_only",
            "plan_type": "free",
            "access_token": "at-secret-value",
            "oauth_refresh_token": "rt_secret_value",
        }
    )

    assert storage.upsert_account(model)
    record = storage.get_account_record("typed-storage@example.com")
    assert record["email"] == "typed-storage@example.com"
    with storage._connect() as connection:
        row = connection.execute(
            "SELECT access_token, oauth_refresh_token, source, register_method, session_type, plan_type, raw_json FROM accounts WHERE email=?",
            ("typed-storage@example.com",),
        ).fetchone()
    assert row["access_token"] == "at-secret-value"
    assert row["oauth_refresh_token"] == "rt_secret_value"
    assert row["source"] == "import"
    assert row["register_method"] == "apple"
    assert row["session_type"] == "at_only"
    assert row["plan_type"] == "free"
    assert "at-secret-value" not in row["raw_json"]
    assert "rt_secret_value" not in row["raw_json"]


def test_storage_keeps_top_level_mailbox_token_from_session_snapshots(tmp_path, monkeypatch):
    """Regression 2026-12-28: a relogin/scan upsert wiped ``accounts.mailbox_token``.

    Session snapshots carry the credential as top-level ``mailbox_token`` while the
    nested ``mailbox`` object has no ``token``. Reading only the nested key persisted
    "", and the desktop inbox read then failed with ``mailbox_credentials_missing``
    (surfaced as "Desktop read backend returned no temporary file").
    """
    database = tmp_path / "accounts.sqlite3"
    store_connection.set_database_path_provider(lambda runtime_config=None: database)
    payload = {
        "email": "snapshot-token@example.com",
        "status": "registered",
        "access_token": "at",
        "mailbox_provider": "remail",
        "mailbox_source": "remail_purchase",
        "mailbox_token": "st-secret-token",
        "purchase_id": "12",
        "mailbox": {"email": "snapshot-token@example.com", "provider": "remail", "source": "remail_purchase"},
    }

    assert storage.upsert_account(payload)
    with storage._connect() as connection:
        row = connection.execute(
            "SELECT mailbox_token, mailbox_provider, purchase_id, raw_json FROM accounts WHERE email=?",
            ("snapshot-token@example.com",),
        ).fetchone()
    assert row["mailbox_token"] == "st-secret-token"
    assert row["mailbox_provider"] == "remail"
    assert row["purchase_id"] == "12"
    assert "st-secret-token" not in row["raw_json"]


def test_storage_persists_safe_account_identity_context(tmp_path, monkeypatch):
    database = tmp_path / "accounts.sqlite3"
    store_connection.set_database_path_provider(lambda runtime_config=None: database)
    base_proxy = "http://user-region-US-sid-OLD1234-t-5:proxy-secret@proxy.example:443"
    registration_proxy = "http://user-region-US-sid-NEW5678-t-5:proxy-secret@proxy.example:443"
    identity = create_registration_identity(
        registration_proxy,
        pool_index=0,
        fingerprint_key="chrome146",
        device_id="device-123",
    )
    account = {
        "email": "identity-storage@example.com",
        "success": True,
        "access_token": "at-secret-value",
        "identity_context": identity,
    }

    assert storage.upsert_account(account)
    record = storage.get_account_record("identity-storage@example.com")
    payload = json.loads(record["raw_json"])

    assert payload["identity_context"] == identity
    assert payload["identity_context"]["proxy_affinity"]["session_id"] == "NEW5678"
    assert "proxy-secret" not in record["raw_json"]
    assert base_proxy not in record["raw_json"]


def test_get_account_records_batches_one_query(tmp_path, monkeypatch):
    database = tmp_path / "accounts.sqlite3"
    store_connection.set_database_path_provider(lambda runtime_config=None: database)
    storage.upsert_account({"email": "batch1@example.com", "access_token": "at1"})
    storage.upsert_account({"email": "BATCH2@Example.com", "access_token": "at2"})
    storage.upsert_account({"email": "batch3@example.com", "access_token": "at3"})

    # Case-insensitive match, and only the requested emails come back.
    rows = storage.get_account_records(["batch1@example.com", "batch2@example.com", "missing@example.com"])
    assert set(rows) == {"batch1@example.com", "batch2@example.com"}
    assert rows["batch1@example.com"]["access_token"] == "at1"
    assert rows["batch2@example.com"]["access_token"] == "at2"

    # Empty / None input is safe.
    assert storage.get_account_records([]) == {}
    assert storage.get_account_records(None) == {}


def test_storage_preserves_prefetched_accounts_check_for_zero_network_promotion(tmp_path):
    import time
    from sms_tool.accounts.account_promotion import has_fresh_complete_prefetched_promotion
    from sms_tool.accounts.promotion_batch import _load_promotion_accounts

    database = tmp_path / "accounts.sqlite3"
    store_connection.set_database_path_provider(lambda runtime_config=None: database)
    aid = "76f0013a-f251-4fc2-8af2-bb2e10b0a580"
    prefetched = {
        "status_code": 200,
        "fetched_at": int(time.time()),
        "body": {
            "accounts": {
                aid: {
                    "account": {"account_id": aid, "structure": "personal", "plan_type": "free"},
                    "entitlement": {"subscription_plan": "chatgptfreeplan", "has_active_subscription": False},
                    "eligible_promo_campaigns": {"plus": {"id": "plus-1-month-free"}},
                }
            }
        },
        "plus_coupon": {
            "status_code": 200,
            "campaign_id": "plus-1-month-free",
            "body": {"coupon": "plus-1-month-free", "state": "not_eligible", "redemption": {"redeemed": False}},
        },
        "team_coupon": {
            "status_code": 200,
            "campaign_id": "team-1-month-free",
            "account_id": aid,
            "body": {"coupon": "team-1-month-free", "state": "offline", "redemption": None},
        },
    }
    assert storage.upsert_account(
        {
            "email": "prefetched@example.com",
            "success": True,
            "access_token": "at-secret-value",
            "prefetched_accounts_check": prefetched,
        }
    )
    loaded = _load_promotion_accounts(["prefetched@example.com"], storage.get_account_record, lambda: [])
    assert len(loaded) == 1
    assert has_fresh_complete_prefetched_promotion(loaded[0]) is True
