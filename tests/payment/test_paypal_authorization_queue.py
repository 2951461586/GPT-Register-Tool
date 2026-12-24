import tempfile
from pathlib import Path
from unittest.mock import patch

from sms_tool.paypal import authorization_queue as queue


class TestPayPalAuthorizationQueueTests:
    def test_enqueue_deduplicates_ba_token_and_redacts_public_payload(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(queue, "queue_path", return_value=Path(tmp) / "queue.json"),
        ):
            first = queue.enqueue_paypal_ba_authorization(
                email="User@example.com",
                approval_url="https://www.paypal.com/agreements/approve?ba_token=BA-ONE",
                batch_id="batch-1",
            )
            second = queue.enqueue_paypal_ba_authorization(
                email="user@example.com",
                approval_url="https://www.paypal.com/agreements/approve?ba_token=BA-ONE",
                batch_id="batch-1",
            )
            stored = queue.list_paypal_ba_authorizations()

        assert first["id"] == second["id"]
        assert len(stored) == 1
        assert stored[0]["approval_url_present"]
        assert stored[0]["ba_token_present"]
        assert "approval_url" not in stored[0]
        assert "ba_token" not in stored[0]

    def test_process_updates_durable_status_and_emits_terminal_event(self):
        events = []
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(queue, "queue_path", return_value=Path(tmp) / "queue.json"),
        ):
            queue.enqueue_paypal_ba_authorization(
                email="user@example.com",
                approval_url="https://www.paypal.com/agreements/approve?ba_token=BA-TWO",
                batch_id="batch-2",
            )
            report = queue.process_paypal_ba_authorizations(
                lambda item: {"ok": True, "status": "completed"},
                progress=events.append,
            )
            stored = queue.list_paypal_ba_authorizations()

        assert report["ok"]
        assert stored[0]["status"] == "completed"
        assert stored[0]["attempts"] == 1
        assert events[-1]["account_terminal"]
        assert events[-1]["operation"] == "paypal_ba_authorize"


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
