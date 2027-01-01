"""Manual reconciliation of payment idempotency records.

``PaymentOperationStore`` blocks replay on ``unknown`` / ``side_effect_started``
records forever. Until now the only way out was deleting
``runtime/payment_operations/<hash>.json`` -- the very file the replay decision
reads. These tests pin the operator exit: list without secrets, resolve with an
explicit verdict, and the replay consequences of each verdict.
"""

from __future__ import annotations

import pytest

from sms_tool.operation_journal import PaymentOperationConflict, PaymentOperationStore


def _stuck(store: PaymentOperationStore, key: str) -> None:
    operation = store.begin(
        payment_method="oaics", operation="protocol_card_pay", idempotency_key=key, operation_id=key
    )
    operation.checkpoint("confirm", "running", side_effect_started=True)
    operation.fail_unknown("confirm", "payment_outcome_unknown")


def test_list_reports_the_blocked_record_without_secrets(tmp_path):
    store = PaymentOperationStore(tmp_path)
    _stuck(store, "secret-batch-account-key")

    rows = store.list_records()

    assert len(rows) == 1
    row = rows[0]
    assert row["replay_blocked"] is True
    assert row["status"] == "unknown"
    assert row["error_code"] == "payment_outcome_unknown"
    assert "secret-batch-account-key" not in str(row)


def test_resolve_failed_reopens_replay(tmp_path):
    store = PaymentOperationStore(tmp_path)
    _stuck(store, "replay-key")
    row = store.list_records()[0]

    outcome = store.resolve(row["idempotency_key_hash"], verdict="failed", note="not charged in dashboard")

    assert outcome["ok"] is True
    assert outcome["replay_allowed"] is True
    resumed = store.begin(payment_method="oaics", operation="protocol_card_pay", idempotency_key="replay-key")
    assert resumed.record["attempt"] == 2
    resumed.close()


def test_resolve_paid_keeps_replay_blocked(tmp_path):
    store = PaymentOperationStore(tmp_path)
    _stuck(store, "paid-key")
    row = store.list_records()[0]

    outcome = store.resolve(row["operation_id"], verdict="paid")

    assert outcome["status"] == "completed"
    assert outcome["replay_allowed"] is False
    with pytest.raises(PaymentOperationConflict):
        store.begin(payment_method="oaics", operation="protocol_card_pay", idempotency_key="paid-key")


def test_resolve_rejects_unknown_id_and_verdict(tmp_path):
    store = PaymentOperationStore(tmp_path)
    _stuck(store, "key")
    row = store.list_records()[0]

    with pytest.raises(ValueError):
        store.resolve("missing-id", verdict="paid")
    with pytest.raises(ValueError):
        store.resolve(row["idempotency_key_hash"], verdict="maybe")
