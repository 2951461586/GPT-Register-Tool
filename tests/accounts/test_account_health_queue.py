import json
import os
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from sms_tool import storage
from sms_tool.store import connection

from sms_tool.accounts import account_health_queue
from sms_tool.accounts.account_health import (
    HealthState,
    liveness_health_result,
    plan_health_result,
)


def test_health_contract_normalizes_plan_and_redacts_credentials():
    result = plan_health_result(
        "User@Example.com",
        {
            "ok": True,
            "status_code": 200,
            "current_plan_type": "plus",
            "promotion_status": "已订阅·Plus",
            "access_token": "must-not-persist",
        },
    ).to_dict()

    assert result["email"] == "user@example.com"
    assert result["state"] == HealthState.HEALTHY.value
    assert result["plan_type"] == "plus"
    assert "access_token" not in result["details"]


def test_health_contract_redacts_camel_case_secret_keys():
    result = plan_health_result(
        "user@example.com",
        {"ok": True, "accessToken": "secret", "refreshToken": "secret", "cookieHeader": "secret"},
    ).to_dict()
    assert "accessToken" not in result["details"]
    assert "refreshToken" not in result["details"]
    assert "cookieHeader" not in result["details"]


def test_queue_sanitizes_mapping_handler_results():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(account_health_queue, "queue_path", return_value=Path(tmp) / "queue.json"),
    ):
        account_health_queue.enqueue_account_health("user@example.com", "plan", auto_start=False)
        account_health_queue.process_account_health_jobs(
            handler=lambda job: {"ok": True, "email": job["email"], "accessToken": "secret"}
        )
        saved = json.loads((Path(tmp) / "queue.json").read_text(encoding="utf-8"))
        assert "accessToken" not in saved[0]["result"]


def test_health_contract_records_recovery_chain_and_final_verification():
    result = liveness_health_result(
        "user@example.com",
        {"ok": False, "status": "token_invalid", "status_code": 401},
        recovery={
            "ok": True,
            "mode": "chatgpt_email_otp",
            "attempts": [{"mode": "oauth_refresh_token"}, {"mode": "web_session"}],
        },
        final_probe={"ok": True, "status": "active", "status_code": 200, "quota_status": "可用"},
    )

    assert result.ok is True
    assert result.recovered is True
    assert result.state == HealthState.RECOVERED.value
    assert result.attempts == ("oauth_refresh_token", "web_session")


def test_queue_deduplicates_active_jobs_and_persists_status():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(
            account_health_queue,
            "queue_path",
            return_value=Path(tmp) / "queue.json",
        ),
    ):
        first = account_health_queue.enqueue_account_health("User@Example.com", "plan", auto_start=False)
        duplicate = account_health_queue.enqueue_account_health("user@example.com", "plan", auto_start=False)
        summary = account_health_queue.process_account_health_jobs(
            handler=lambda job: {
                "ok": True,
                "email": job["email"],
                "check": job["kind"],
                "state": "healthy",
            }
        )

        assert duplicate["id"] == first["id"]
        assert summary["completed"] == 1
        saved = json.loads((Path(tmp) / "queue.json").read_text(encoding="utf-8"))
        assert saved[0]["status"] == "completed"
        assert saved[0]["attempts"] == 1


def test_queue_worker_concurrency_is_bounded():
    active = 0
    maximum = 0
    lock = threading.Lock()

    def handler(job):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return {"ok": True, "email": job["email"], "check": job["kind"], "state": "healthy"}

    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(
            account_health_queue,
            "queue_path",
            return_value=Path(tmp) / "queue.json",
        ),
    ):
        for index in range(6):
            account_health_queue.enqueue_account_health(f"user{index}@example.com", "deep_liveness", auto_start=False)
        summary = account_health_queue.process_account_health_jobs(workers=2, handler=handler)

    assert summary["processed"] == 6
    assert maximum == 2


def test_queue_serializes_jobs_for_the_same_account():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(
            account_health_queue,
            "queue_path",
            return_value=Path(tmp) / "queue.json",
        ),
    ):
        account_health_queue.enqueue_account_health("same@example.com", "plan", auto_start=False)
        account_health_queue.enqueue_account_health("same@example.com", "deep_liveness", auto_start=False)
        first = account_health_queue.process_account_health_jobs(
            workers=2,
            handler=lambda job: {
                "ok": True,
                "email": job["email"],
                "check": job["kind"],
                "state": "healthy",
            },
        )
        second = account_health_queue.process_account_health_jobs(
            workers=2,
            handler=lambda job: {
                "ok": False,
                "email": job["email"],
                "check": job["kind"],
                "state": "token_invalid",
            },
        )

    assert first["processed"] == 1
    assert second["processed"] == 1
    assert second["completed"] == 1
    assert second["results"][0]["result"]["state"] == "token_invalid"


def test_pid_alive_never_emits_console_ctrl_events():
    """os.kill(pid, 0) aliases signal.CTRL_C_EVENT (which is 0) on Windows.

    Probing our own worker pid therefore broadcast a Ctrl+C to the process
    group. CI runners create step processes with CREATE_NEW_PROCESS_GROUP, so
    the current pid is also a group id and the event came straight back and
    aborted the pytest session with KeyboardInterrupt.
    """
    calls = []
    with patch.object(os, "kill", side_effect=lambda *args: calls.append(args)):
        assert account_health_queue._pid_alive(os.getpid()) is True

    if os.name == "nt":
        assert calls == []
    else:
        assert calls == [(os.getpid(), 0)]


def test_pid_alive_rejects_invalid_pids():
    assert account_health_queue._pid_alive(0) is False
    assert account_health_queue._pid_alive(-1) is False


def test_running_item_owned_by_current_process_is_not_recovered():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(
            account_health_queue,
            "queue_path",
            return_value=Path(tmp) / "queue.json",
        ),
    ):
        account_health_queue._write_unlocked(
            [
                {
                    "id": "job-owned-by-us",
                    "email": "owner@example.com",
                    "kind": "plan",
                    "status": "running",
                    "worker_pid": os.getpid(),
                    "updated_at": int(time.time()),
                    "attempts": 1,
                    "last_error": "",
                }
            ]
        )
        items = account_health_queue._load_unlocked()

    assert len(items) == 1
    assert items[0]["status"] == "running"
    assert items[0]["last_error"] == ""


def test_recover_account_health_queue_expires_old_pending_jobs():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(
            account_health_queue,
            "queue_path",
            return_value=Path(tmp) / "queue.json",
        ),
    ):
        account_health_queue._write_unlocked(
            [
                {
                    "id": "old-pending",
                    "email": "missing@example.com",
                    "kind": "plan",
                    "status": "pending",
                    "created_at": int(time.time()) - 7200,
                    "updated_at": int(time.time()) - 7200,
                }
            ]
        )
        summary = account_health_queue.recover_account_health_queue(pending_ttl_seconds=3600)
        saved = json.loads((Path(tmp) / "queue.json").read_text(encoding="utf-8"))

    assert summary["expired"] == 1
    assert saved[0]["status"] == "failed"
    assert saved[0]["last_error"] == "queue_item_expired"


def test_expired_running_lease_is_recovered_even_when_pid_is_alive():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(
            account_health_queue,
            "queue_path",
            return_value=Path(tmp) / "queue.json",
        ),
    ):
        account_health_queue._write_unlocked(
            [
                {
                    "id": "expired-lease",
                    "email": "owner@example.com",
                    "kind": "plan",
                    "status": "running",
                    "worker_pid": os.getpid(),
                    "lease_id": "old",
                    "lease_expires_at": int(time.time()) - 1,
                    "updated_at": int(time.time()),
                }
            ]
        )
        summary = account_health_queue.recover_account_health_queue()
        saved = json.loads((Path(tmp) / "queue.json").read_text(encoding="utf-8"))

    assert summary["recovered"] == 1
    assert saved[0]["status"] == "pending"
    assert "lease_id" not in saved[0]


def test_worker_claim_installs_and_clears_lease():
    observed = {}

    def handler(job):
        path = account_health_queue.queue_path()
        saved = json.loads(path.read_text(encoding="utf-8"))
        observed.update(saved[0])
        return {"ok": True, "email": job["email"], "check": job["kind"], "state": "healthy"}

    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(
            account_health_queue,
            "queue_path",
            return_value=Path(tmp) / "queue.json",
        ),
    ):
        account_health_queue.enqueue_account_health("lease@example.com", "plan", auto_start=False)
        account_health_queue.process_account_health_jobs(handler=handler)
        saved = json.loads((Path(tmp) / "queue.json").read_text(encoding="utf-8"))

    assert observed["lease_id"]
    assert observed["lease_expires_at"] > observed["updated_at"]
    assert saved[0]["status"] == "completed"
    assert "lease_id" not in saved[0]


def test_storage_persists_unified_health_result_without_token():
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "accounts.sqlite3"
        with connection.database_path_override(db_path):
            assert storage.upsert_account({"email": "health@example.com", "success": True, "access_token": "secret-at"})
            assert storage.mark_account_health_result(
                "health@example.com",
                {
                    "ok": True,
                    "check": "plan",
                    "state": "healthy",
                    "plan_type": "plus",
                    "access_token": "must-not-persist-in-health",
                },
            )
            record = storage.get_account_record("health@example.com")
            raw = json.loads(record["raw_json"])

    assert record["plan_type"] == "plus"
    assert raw["account_health"]["checks"]["plan"]["state"] == "healthy"
    assert "access_token" not in raw["account_health"]["checks"]["plan"]


def test_deep_liveness_runs_light_probe_recovery_and_final_probe():
    record = {"email": "recover@example.com", "access_token": "new-at", "raw_json": "{}"}
    report = {
        "results": [
            {
                "email": "recover@example.com",
                "ok": True,
                "probe_ok": True,
                "persisted": True,
                "probe": {
                    "ok": True,
                    "status": "active",
                    "status_code": 200,
                    "quota_status": "可用",
                },
                "relogin": {"ok": True, "mode": "chatgpt_email_otp"},
            }
        ],
    }
    with (
        patch("sms_tool.storage.get_account_record", return_value=record),
        patch("sms_tool.storage.mark_account_health_result", return_value=True) as persist,
        patch(
            "sms_tool.accounts.recovery_batch.refresh_local_quota_statuses",
            return_value=report,
        ) as workflow,
    ):
        result = account_health_queue._handle_job(
            {
                "id": "job-id",
                "email": "recover@example.com",
                "kind": "deep_liveness",
            }
        )

    assert result.ok is True
    assert result.recovered is True
    assert result.state == "recovered"
    workflow.assert_called_once_with(
        emails=["recover@example.com"],
        workers=1,
        proxy=None,
        relogin_on_401=True,
        relogin_mode="auto",
        relogin_timeout=300,
        batch_timeout=900,
        account_timeout=360,
    )
    persist.assert_called_once()


def test_background_loop_stops_quietly_at_interpreter_shutdown():
    """A daemon thread must not print a traceback while the process exits.

    ``ThreadPoolExecutor.submit`` raises ``RuntimeError`` once the interpreter is
    tearing down. That is not a queue defect -- the process is exiting and the
    pending jobs are already on disk -- but an unhandled daemon exception landed
    on stderr *after* a 5/5-successful batch summary (2026-11-19), where it reads
    like a failure.
    """
    shutdown = RuntimeError(account_health_queue.SHUTDOWN_SUBMIT_ERROR)
    with patch.object(account_health_queue, "process_account_health_jobs", side_effect=shutdown):
        account_health_queue._background_loop(workers=1)  # must return, not raise


def test_background_loop_still_surfaces_a_real_runtime_error():
    """Only the shutdown message is swallowed; every other RuntimeError propagates."""
    with patch.object(account_health_queue, "process_account_health_jobs", side_effect=RuntimeError("queue corrupt")):
        with pytest.raises(RuntimeError, match="queue corrupt"):
            account_health_queue._background_loop(workers=1)


def test_background_loop_clears_the_worker_slot_on_the_shutdown_path():
    """The ``finally`` still releases ``_WORKER`` so a later start can spawn again."""
    shutdown = RuntimeError(account_health_queue.SHUTDOWN_SUBMIT_ERROR)
    with (
        patch.object(account_health_queue, "process_account_health_jobs", side_effect=shutdown),
        patch.object(account_health_queue, "_WORKER", new=threading.current_thread()),
    ):
        account_health_queue._background_loop(workers=1)
        assert account_health_queue._WORKER is None


def test_batch_writes_the_queue_once_per_flush_not_once_per_job():
    """The per-job whole-file rewrite was O(n^2): 200 rows took 2.26 s (12.5 ms/job).

    Pin the write count, not the wall clock: 50 finished jobs must land in a
    handful of ``_write_unlocked`` calls (claim + one per flush), never 50.
    """
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(account_health_queue, "queue_path", return_value=Path(tmp) / "queue.json"),
    ):
        for index in range(50):
            account_health_queue.enqueue_account_health(f"u{index}@example.com", "plan", auto_start=False)
        writes = {"n": 0}
        original_write = account_health_queue._write_unlocked

        def counting_write(items):
            writes["n"] += 1
            return original_write(items)

        with patch.object(account_health_queue, "_write_unlocked", side_effect=counting_write):
            summary = account_health_queue.process_account_health_jobs(
                workers=4,
                handler=lambda job: {"ok": True, "email": job["email"], "check": job["kind"], "state": "healthy"},
            )

        assert summary["processed"] == 50
        assert summary["completed"] == 50
        # 1 claim write + ceil(50 / _UPDATE_FLUSH_EVERY) flushes, nowhere near one per job.
        assert writes["n"] <= 1 + (50 // account_health_queue._UPDATE_FLUSH_EVERY) + 1
        saved = json.loads((Path(tmp) / "queue.json").read_text(encoding="utf-8"))
        assert all(item["status"] == "completed" for item in saved)


def test_update_many_applies_all_changes_in_one_pass_and_skips_unknown_ids():
    with (
        tempfile.TemporaryDirectory() as tmp,
        patch.object(account_health_queue, "queue_path", return_value=Path(tmp) / "queue.json"),
    ):
        first = account_health_queue.enqueue_account_health("a@example.com", "plan", auto_start=False)
        second = account_health_queue.enqueue_account_health("b@example.com", "plan", auto_start=False)

        updated = account_health_queue._update_many(
            [
                (first["id"], {"status": "completed", "result": {"ok": True}, "last_error": ""}),
                (second["id"], {"status": "failed", "result": {}, "last_error": "boom"}),
                ("missing-id", {"status": "completed"}),
            ]
        )

        assert set(updated) == {first["id"], second["id"]}
        assert updated[first["id"]]["status"] == "completed"
        assert updated[second["id"]]["last_error"] == "boom"
        assert "worker_pid" not in updated[second["id"]]
        assert account_health_queue._update_many([]) == {}
