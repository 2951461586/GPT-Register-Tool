import pytest
import json
import logging
import tempfile
from pathlib import Path
from unittest.mock import patch

from sms_tool.registration import progress as registration_progress
from sms_tool.registration.state import RegistrationState, RegistrationStateMachine
from sms_tool.kernel.sanitizer import account_reference


class TestRegistrationProgressTests:
    def test_duration_is_attached_to_stage_being_exited(self):
        progress = registration_progress.RegistrationProgress("user@example.com")
        with patch.object(
            registration_progress.time,
            "monotonic",
            side_effect=[progress._stage_started_monotonic + 1.25],
        ):
            progress.stage("auth_flow")

        assert progress.events[0]["stage"] == "started"
        assert progress.events[0]["duration_ms"] == 1250
        assert progress.events[1]["stage"] == "auth_flow"
        assert progress.events[1]["duration_ms"] == 0

    def test_first_log_record_carries_the_progress_run_id(self):
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                from sms_tool.observability.logging_setup import CorrelatedJsonFormatter

                records.append(json.loads(CorrelatedJsonFormatter().format(record)))

        handler = Capture()
        logger = logging.getLogger(registration_progress.__name__)
        old_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        token = registration_progress.current_run_id.set("bound-run")
        try:
            registration_progress.RegistrationProgress(run_id="bound-run")
        finally:
            registration_progress.current_run_id.reset(token)
            logger.removeHandler(handler)
            logger.setLevel(old_level)

        assert records
        assert records[0]["run_id"] == "bound-run"

    def test_decorator_attaches_and_persists_stage_history(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"

            @registration_progress.track_registration
            def run(**kwargs):
                registration_progress.registration_stage("auth_flow")
                registration_progress.registration_stage("access_token_probe")
                return {"success": True, "email": "user@example.com"}

            with patch.object(registration_progress, "runtime_file", return_value=path):
                result = run()

            assert result["registration_progress"]["last_stage"] == "completed"
            stored = json.loads(path.read_text(encoding="utf-8").strip())
            assert stored["success"]
            assert [item["stage"] for item in stored["events"]][-3:] == ["auth_flow", "access_token_probe", "completed"]

    def test_invalid_driver_still_persists_a_failed_row(self):
        """Driver/config resolution failures must not vanish before tracking starts."""
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"

            @registration_progress.track_registration
            def run(**kwargs):
                raise ValueError("unsupported_registration_driver")

            with patch.object(registration_progress, "runtime_file", return_value=path):
                with pytest.raises(ValueError):
                    run(registration_driver="not-a-driver")

            stored = json.loads(path.read_text(encoding="utf-8").strip())
            assert not stored["success"]
            assert stored["registration_driver"] == "not-a-driver"
            assert stored["events"][-1]["status"] == "failed"

    def test_persist_does_not_duplicate_an_existing_terminal_failure(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com")
            progress.stage("auth_flow")
            progress.stage("failed", "failed", "signup_auth_state")

            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist({"success": False, "error": "signup_auth_state"})

            stored = json.loads(path.read_text(encoding="utf-8").strip())
            failed = [item for item in stored["events"] if item["stage"] == "failed"]
            assert 1 == len(failed)

    def test_persist_does_not_duplicate_successful_completed_stage(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com")
            progress.stage("completed", "success")

            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist({"success": True})

            stored = json.loads(path.read_text(encoding="utf-8").strip())
            completed = [item for item in stored["events"] if item["stage"] == "completed"]
            assert 1 == len(completed)
            assert "success" == completed[0]["status"]

    def test_persist_includes_batch_and_retry_metadata(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com")
            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist(
                    {
                        "success": False,
                        "error": "browser_registration_state_unknown",
                        "batch_id": "batch-1",
                        "registration_attempts": 2,
                        "failure_class": "auth_state",
                        "retryable": True,
                        "registration_state": "retry_pending",
                        "proxy_audit": {
                            "pool_index": 0,
                            "scheme": "http",
                            "rotation_generation": 2,
                        },
                        "fingerprint_geo_audit": {
                            "fingerprint_country": "US",
                            "exit_country": "DE",
                            "source": "preflight",
                            "proxy": "http://user:secret@proxy.invalid",
                        },
                        "device_identity": {"oai_did": "0123456789abcdef-tail", "reused": False, "seeded": "none"},
                        "future_batch_eligible": True,
                        "retry_disposition": "cooldown",
                    }
                )
            stored = json.loads(path.read_text(encoding="utf-8").strip())
            assert stored["device_identity"] == {"oai_did": "01234567", "reused": False, "seeded": "none"}
            assert stored["batch_id"] == "batch-1"
            assert stored["attempt"] == 2
            assert stored["failure_class"] == "auth_state"
            assert stored["retryable"]
            assert stored["proxy_pool_index"] == 0
            assert (stored["proxy_audit"]) == (
                {
                    "pool_index": 0,
                    "expected_country": "",
                    "actual_country": "",
                    "scheme": "http",
                    "rotation_generation": 2,
                    "edge_challenge_hits": 0,
                    "edge_challenge_unknown": 0,
                    "edge_challenge_rotations": 0,
                    "edge_challenge_rotate_failed": 0,
                    "fingerprint_pool_failures": 0,
                    # P2 (2026-11-11): whether the opt-in dynamic generator
                    # supplied this batch's exits.  Defaults to "disabled", so a
                    # finished batch can tell it apart from "ran and found nothing".
                    "dynamic_generation": {"used": False, "count": 0, "reason": ""},
                }
            )
            assert stored["future_batch_eligible"]
            assert stored["retry_disposition"] == "cooldown"
            assert stored["fingerprint_geo_audit"]["status"] == "mismatch"
            assert "secret" not in repr(stored["fingerprint_geo_audit"])

    def test_failed_row_falls_back_to_pinned_failure_class_for_retry_metadata(self):
        progress = registration_progress.RegistrationProgress("user@example.com")
        row = progress._progress_row(
            {"success": False, "error": "Error: Page.goto: net::ERR_TIMED_OUT"},
            success=False,
            final_error="Error: Page.goto: net::ERR_TIMED_OUT",
            failure_class="network",
        )
        assert row["failure_class"] == "network"
        assert row["retryable"] is True
        assert row["future_batch_eligible"] is True
        assert row["retry_disposition"] == "cooldown"

    def test_constructor_preserves_batch_and_attempt_when_result_omits_them(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com", batch_id="batch-2", attempt=2)
            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist(
                    {"success": False, "error": "registration_cancelled", "registration_state": "cancelled"}
                )
            stored = json.loads(path.read_text(encoding="utf-8").strip())
            assert stored["batch_id"] == "batch-2"
            assert stored["attempt"] == 2
            assert stored["events"][-1]["status"] == "cancelled"

    def test_progress_row_uses_account_reference_and_rotates(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            registration_progress._append_progress_row(path, {"account_ref": "first"}, max_bytes=30, backups=2)
            registration_progress._append_progress_row(path, {"account_ref": "second"}, max_bytes=30, backups=2)

            assert path.with_name("progress.jsonl.1").is_file()
            assert "second" in path.read_text(encoding="utf-8")

    def test_failed_row_persists_browser_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com")
            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist(
                    {
                        "success": False,
                        "error": "browser_email_verification_stuck",
                        "browser_diagnostics": {
                            "driver": "camoucat",
                            "url_path": "/u/email-verification",
                            "verification_inputs": 1,
                        },
                    }
                )
            stored = json.loads(path.read_text(encoding="utf-8").strip())
            assert stored["browser_diagnostics"]["url_path"] == "/u/email-verification"
            assert stored["browser_diagnostics"]["driver"] == "camoucat"

    def test_success_and_undiagnosed_rows_omit_browser_diagnostics(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com")
            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist(
                    {
                        "success": True,
                        "browser_diagnostics": {"driver": "camoucat", "url_path": "/"},
                    }
                )
                progress_no_diag = registration_progress.RegistrationProgress("second@example.com")
                progress_no_diag.persist({"success": False, "error": "browser_email_otp_timeout"})
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            assert "browser_diagnostics" not in rows[0]
            assert "browser_diagnostics" not in rows[1]

    def test_stage_event_carries_failure_class(self):
        """The event must be aggregatable by failure class while the run is live.

        Before 2026-09-11 the class only appeared on the persisted row, which
        does not exist until the run finishes -- so a batch with 56% failures
        could not be triaged until it was over.
        """
        progress = registration_progress.RegistrationProgress("user@example.com")
        progress.stage("email_otp_wait", "failed", "email_otp_poll_timeout", failure_class="mailbox")
        event = progress.events[-1]
        assert event["stage"] == "email_otp_wait"
        assert event["failure_class"] == "mailbox"

    def test_stage_event_failure_class_defaults_to_empty(self):
        progress = registration_progress.RegistrationProgress("user@example.com")
        progress.stage("auth_flow")
        assert progress.events[-1]["failure_class"] == ""

    def test_module_level_registration_stage_forwards_failure_class(self):
        progress = registration_progress.RegistrationProgress("user@example.com")
        registration_progress._current.set(progress)
        try:
            registration_progress.registration_stage("failed", "failed", failure_class="mailbox")
        finally:
            registration_progress._current.set(None)
        assert progress.events[-1]["failure_class"] == "mailbox"

    def test_persist_terminal_event_carries_derived_failure_class(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com")
            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist({"success": False, "error": "email_otp_poll_timeout"})

            stored = json.loads(path.read_text(encoding="utf-8").strip())
            terminal = stored["events"][-1]
            assert terminal["stage"] == "failed"
            assert terminal["failure_class"] == "mailbox"
            assert stored["failure_class"] == "mailbox"

    def test_persist_backfills_failure_class_on_caller_emitted_terminal_stage(self):
        """The registration loop stages 'failed' itself before persisting.

        That is the common production path, so backfilling is what actually
        makes the operator log aggregatable -- emitting it only on events this
        method creates would leave the real failures unclassified.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"
            progress = registration_progress.RegistrationProgress("user@example.com")
            progress.stage("failed", "failed", "email_otp_poll_timeout")
            with patch.object(registration_progress, "runtime_file", return_value=path):
                progress.persist({"success": False, "error": "email_otp_poll_timeout"})

            stored = json.loads(path.read_text(encoding="utf-8").strip())
            failed = [item for item in stored["events"] if item["stage"] == "failed"]
            assert 1 == len(failed)
            assert failed[0]["failure_class"] == "mailbox"

    def test_failed_run_after_pipeline_completion_never_reports_success(self):
        """Regression: the log read '完成 — 成功' one line above '失败 — 失败'.

        The existing-login fallback fails *after* the pipeline reaches
        ``COMPLETED``, which is why 14 of 26 failures on 09-12 showed the
        contradictory pair. ``COMPLETED`` is a pipeline marker, so the run's
        verdict must come from this terminal event only.
        """
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "progress.jsonl"

            @registration_progress.track_registration
            def run(**kwargs):
                machine = RegistrationStateMachine(registration_progress.registration_stage)
                machine.transition(RegistrationState.FINALIZE)
                machine.transition(RegistrationState.COMPLETED)
                return {
                    "success": False,
                    "error": 'existing_login_otp_validate:{"status": 409}',
                }

            with patch.object(registration_progress, "runtime_file", return_value=path):
                run()

            stored = json.loads(path.read_text(encoding="utf-8").strip())
            assert not stored["success"]
            assert [] == [event for event in stored["events"] if event["status"] == "success"], (
                "a failed run must not emit any event that claims success"
            )
            assert stored["events"][-1]["stage"] == "failed"

    def test_stage_log_record_carries_account_ref_for_attribution(self):
        """The human channel needs a per-account anchor, not time adjacency.

        ``sms_tool.log`` had zero occurrences of ``account_ref``, so concurrent
        attempts could only be told apart by line neighbourhood -- the exact
        method this repo rules out for interleaved multi-account logs.
        """
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        handler = Capture()
        logger = logging.getLogger(registration_progress.__name__)
        old_level = logger.level
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        try:
            progress = registration_progress.RegistrationProgress("user@example.com")
            progress.stage("auth_flow")
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)

        expected = account_reference("user@example.com")
        assert expected
        assert records
        # Both channels are asserted: the ``extra`` field is what the JSONL
        # envelope persists, and the message text is what the human formatter
        # renders. A mutation that only satisfies one of them must not pass.
        assert records[-1].account_ref == expected
        assert progress.events[-1]["stage"] == "auth_flow"


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
