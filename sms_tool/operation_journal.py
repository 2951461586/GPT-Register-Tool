"""Provider-neutral durable idempotency and recovery journal.

This module owns one thing: a cross-process, restart-surviving record of "this
operation was already attempted", so a side effect that already started is never
replayed blindly.  It is not payment-specific -- the registration persistence
path uses it for exactly the same reason the payment path does -- so it lives
here rather than in a PayPal- or payment-named module.

The type names (``PaymentOperation``, ``PaymentOperationStore``,
``PaymentOperationConflict``) are historical and deliberately unchanged: five
``pay_link`` modules and their tests import them by name.  ``payment_wire`` sets
the precedent -- a neutral kernel keeping ``PayPalHttpError`` as its failure
vocabulary -- and renaming is a mechanical follow-up, not a boundary fix.

Two boundaries this module keeps:

* **Dependency direction.**  It imports the shared result contract
  (``payment_contracts.PaymentResult``, the domain-contract layer every workflow
  may use) and no provider adapter.  Its own module graph therefore contains no
  protocol or provider module.
* **On-disk location.**  The ledger directory keeps its historical name
  (``payment_operations``).  Renaming it would orphan the replay guard of an
  in-flight batch on upgrade -- the exact restart the guard exists for.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from .kernel.cross_process_gate import CrossProcessSemaphore, GateTimeoutError
from .kernel.native_loader import load_native_module
from .kernel.paths import runtime_file
from .kernel.payment_contract import PaymentResult
from .kernel.sanitizer import sanitize_text

_NATIVE_OPERATION_JOURNAL = load_native_module(
    "sms-kernel-rs",
    "sms_kernel_rs.operation_journal",
    "RUST_ANYTHING_UNIT_OPERATION_JOURNAL",
)
_NATIVE_HASH_PUBLIC_OPERATION_ID = getattr(_NATIVE_OPERATION_JOURNAL, "_hash_public_operation_id", None)


SCHEMA_VERSION = 1

#: Historical on-disk name for the ledger directory.  Changing it would orphan
#: the replay guard of a batch that is mid-flight during the upgrade.
LEDGER_DIR = "payment_operations"


class PaymentOperationConflict(RuntimeError):
    """Raised when replay could duplicate a completed or uncertain payment."""

    def __init__(self, record: Mapping[str, Any]) -> None:
        self.record = dict(record)
        status = str(self.record.get("status") or "unknown")
        super().__init__(f"payment operation cannot be replayed while status is {status}")


@dataclass
class PaymentOperation:
    path: Path
    gate: CrossProcessSemaphore
    record: dict[str, Any]
    _closed: bool = False

    @property
    def operation_id(self) -> str:
        return str(self.record["operation_id"])

    @property
    def idempotency_key_hash(self) -> str:
        return str(self.record["idempotency_key_hash"])

    def checkpoint(
        self,
        stage: str,
        state: str = "running",
        *,
        side_effect_started: bool | None = None,
        error_code: str = "",
    ) -> None:
        if self._closed:
            return
        self.record["sequence"] = int(self.record.get("sequence") or 0) + 1
        self.record["stage"] = str(stage or "unknown")
        self.record["status"] = str(state or "running")
        self.record["updated_at"] = int(time.time())
        if side_effect_started is not None:
            self.record["side_effect_started"] = bool(side_effect_started)
        if error_code:
            self.record["error_code"] = sanitize_text(error_code)[:120]
        _atomic_write(self.path, self.record)

    def finish(self, result: Mapping[str, Any]) -> None:
        # The shared result contract, not a payment adapter: it is how every
        # workflow names a terminal outcome, and both lanes pass through here.
        contract = PaymentResult.from_mapping(result)
        self.record.update(
            {
                "status": contract.outcome.status,
                "stage": contract.error.stage or "completed",
                "side_effect_started": contract.outcome.side_effect_started,
                "requires_reconciliation": contract.outcome.requires_reconciliation,
                "retryable": contract.error.retryable,
                "error_code": sanitize_text(contract.error.code)[:120],
                "updated_at": int(time.time()),
                "finished_at": int(time.time()),
                "sequence": int(self.record.get("sequence") or 0) + 1,
            }
        )
        _atomic_write(self.path, self.record)
        self.close()

    def fail_unknown(self, stage: str, error_code: str) -> None:
        self.record.update(
            {
                "status": "unknown",
                "stage": str(stage or "executor"),
                "side_effect_started": True,
                "requires_reconciliation": True,
                "retryable": False,
                "error_code": sanitize_text(error_code)[:120],
                "updated_at": int(time.time()),
                "finished_at": int(time.time()),
                "sequence": int(self.record.get("sequence") or 0) + 1,
            }
        )
        _atomic_write(self.path, self.record)
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.gate.release()
        # The gate name is ``payment-operation-<sha256(idempotency_key>)``, an
        # unbounded namespace: without this the store leaves one empty slot file
        # plus one empty directory behind per idempotency key forever (806 had
        # accumulated).  Idempotency lives in the record file, not in the gate
        # directory, so removing the directory cannot lose a replay decision.
        self.gate.discard()


class PaymentOperationStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    @classmethod
    def from_config(cls, config: Mapping[str, Any]) -> "PaymentOperationStore":
        return cls(runtime_file(config, LEDGER_DIR))

    def begin(
        self,
        *,
        payment_method: str,
        operation: str,
        idempotency_key: str,
        operation_id: str = "",
    ) -> PaymentOperation:
        key = str(idempotency_key or operation_id or uuid.uuid4().hex)
        key_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()
        path = self.root / f"{key_hash}.json"
        gate = CrossProcessSemaphore(
            f"payment-operation-{key_hash}",
            1,
            base_dir=self.root,
        )
        try:
            gate.acquire(timeout=30)
        except GateTimeoutError as exc:
            previous = _read_record(path)
            raise PaymentOperationConflict(
                previous
                or {
                    "status": "running",
                    "stage": "idempotency",
                    "side_effect_started": False,
                    "requires_reconciliation": True,
                    "operation_id": str(operation_id or ""),
                    "idempotency_key_hash": key_hash,
                }
            ) from exc
        try:
            previous = _read_record(path)
            if previous and not _replay_allowed(previous):
                raise PaymentOperationConflict(previous)
            attempt = int(previous.get("attempt") or 0) + 1 if previous else 1
            record = {
                "schema_version": SCHEMA_VERSION,
                "operation_id": _public_operation_id(operation_id),
                "idempotency_key_hash": key_hash,
                "payment_method": str(payment_method or ""),
                "operation": str(operation or "extract_link"),
                "attempt": attempt,
                "sequence": 1,
                "status": "running",
                "stage": "created",
                "side_effect_started": False,
                "requires_reconciliation": False,
                "retryable": False,
                "error_code": "",
                "started_at": int(time.time()),
                "updated_at": int(time.time()),
                "finished_at": 0,
                "recovered_from_stale": bool(previous and previous.get("status") == "running"),
            }
            _atomic_write(path, record)
            return PaymentOperation(path=path, gate=gate, record=record)
        except BaseException:
            gate.release()
            # No ``PaymentOperation`` escapes this branch, so ``close()`` never
            # runs and the discard has to happen here too.
            gate.discard()
            raise

    def list_records(self) -> list[dict[str, Any]]:
        """Credential-free summary rows of every ledger record, newest first."""
        rows: list[dict[str, Any]] = []
        for path in sorted(self.root.glob("*.json")):
            try:
                record = _read_record(path)
            except PaymentOperationConflict:
                continue
            if not record:
                continue
            rows.append(
                {
                    "idempotency_key_hash": str(record.get("idempotency_key_hash") or path.stem),
                    "operation_id": str(record.get("operation_id") or ""),
                    "status": str(record.get("status") or "unknown"),
                    "stage": str(record.get("stage") or ""),
                    "payment_method": str(record.get("payment_method") or ""),
                    "operation": str(record.get("operation") or ""),
                    "attempt": int(record.get("attempt") or 0),
                    "side_effect_started": bool(record.get("side_effect_started")),
                    "requires_reconciliation": bool(record.get("requires_reconciliation")),
                    "replay_blocked": not _replay_allowed(record),
                    "reconciled_verdict": str(record.get("reconciled_verdict") or ""),
                    "error_code": str(record.get("error_code") or ""),
                    "updated_at": int(record.get("updated_at") or 0),
                    "finished_at": int(record.get("finished_at") or 0),
                }
            )
        rows.sort(key=lambda row: (-int(row["updated_at"]), row["idempotency_key_hash"]))
        return rows

    def resolve(self, record_id: str, *, verdict: str, note: str = "") -> dict[str, Any]:
        """Close one record after a manual check of the provider side.

        ``verdict="paid"`` finalizes it (no replay), ``verdict="failed"`` marks
        the side effect as not charged and re-opens replay with a replacement
        card.  The record is never deleted: that file is the replay guard.
        """
        wanted = str(record_id or "").strip().lower()
        if not wanted:
            raise ValueError("payment_operation_id_required")
        normalized = "paid" if verdict in {"paid", "completed"} else "failed" if verdict == "failed" else ""
        if not normalized:
            raise ValueError(f"payment_operation_verdict_invalid:{verdict}")
        path = self.root / f"{wanted}.json"
        if not path.is_file():
            path = next(
                (
                    candidate
                    for candidate in sorted(self.root.glob("*.json"))
                    if wanted
                    in {candidate.stem.lower(), str(_read_record(candidate).get("operation_id") or "").lower()}
                ),
                None,
            )
            if path is None:
                raise ValueError("payment_operation_not_found")
        record = _read_record(path)
        if not record:
            raise ValueError("payment_operation_not_found")
        now = int(time.time())
        paid = normalized == "paid"
        record.update(
            {
                "status": "completed" if paid else "failed",
                "requires_reconciliation": False,
                "retryable": not paid,
                "reconciled_verdict": normalized,
                "reconciled_at": now,
                "reconciled_note": sanitize_text(str(note or ""))[:200],
                "updated_at": now,
                "finished_at": now,
                "sequence": int(record.get("sequence") or 0) + 1,
            }
        )
        _atomic_write(path, record)
        return {
            "ok": True,
            "idempotency_key_hash": str(record.get("idempotency_key_hash") or path.stem),
            "operation_id": str(record.get("operation_id") or ""),
            "status": record["status"],
            "reconciled_verdict": normalized,
            "replay_allowed": _replay_allowed(record),
        }


def conflict_result(conflict: PaymentOperationConflict) -> dict[str, Any]:
    previous = conflict.record
    uncertain = bool(
        previous.get("requires_reconciliation")
        or previous.get("side_effect_started")
        or previous.get("status") in {"running", "unknown", "timed_out"}
    )
    return {
        "ok": False,
        "status": "unknown" if uncertain else "failed",
        "error": sanitize_text(str(conflict)),
        "error_code": "payment_operation_reconciliation_required"
        if uncertain
        else "payment_operation_already_finalized",
        "error_stage": str(previous.get("stage") or "idempotency"),
        "retryable": False,
        "side_effect_started": bool(previous.get("side_effect_started")),
        "requires_reconciliation": uncertain,
        "operation_id": str(previous.get("operation_id") or ""),
        "idempotency_key_hash": str(previous.get("idempotency_key_hash") or ""),
    }


def _replay_allowed(record: Mapping[str, Any]) -> bool:
    if record.get("requires_reconciliation"):
        return False
    # A side effect that already started blocks replay -- unless an operator
    # closed the record after checking the provider side (``resolve`` wrote a
    # ``reconciled_verdict``; only "failed" re-opens the replay path).
    if record.get("side_effect_started") and not record.get("reconciled_verdict"):
        return False
    status = str(record.get("status") or "unknown")
    if status == "running":
        return True
    return status in {"failed", "timed_out"} and record.get("retryable") is True


def _hash_public_operation_id(raw: Any) -> str:
    if _NATIVE_HASH_PUBLIC_OPERATION_ID is not None and isinstance(raw, (str, type(None))):
        return str(_NATIVE_HASH_PUBLIC_OPERATION_ID(raw))
    text = str(raw or "").strip()
    if re.fullmatch(r"[0-9a-f]{32}", text, re.IGNORECASE):
        return text.lower()
    return "op_" + hashlib.sha256(text.encode("utf-8")).hexdigest()[:24]


def _public_operation_id(value: Any) -> str:
    """Keep correlation IDs opaque even when callers derive them from emails or URLs."""
    raw = str(value or uuid.uuid4().hex).strip()
    return _hash_public_operation_id(raw)


def _read_record(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError) as exc:
        raise PaymentOperationConflict(
            {
                "status": "unknown",
                "stage": "operation_journal",
                "side_effect_started": True,
                "requires_reconciliation": True,
                "error_code": f"operation_journal_{type(exc).__name__.lower()}",
            }
        ) from exc
    return dict(value) if isinstance(value, Mapping) else {}


def _atomic_write(path: Path, value: Mapping[str, Any]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(dict(value), ensure_ascii=False, sort_keys=True, indent=2),
        encoding="utf-8",
    )
    temporary.replace(path)


__all__ = [
    "PaymentOperation",
    "PaymentOperationConflict",
    "PaymentOperationStore",
    "conflict_result",
]
