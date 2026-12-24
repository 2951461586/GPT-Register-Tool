import tempfile
from pathlib import Path

from sms_tool import storage
from sms_tool.store import connection
from sms_tool.kernel.error_classification import classify_error
from sms_tool.registration.outcome import _registration_outcome, _retain_registration_checkpoint


class TestRegistrationCheckpointTests:
    def test_post_create_transport_failure_retains_checkpoint_for_probe_retry(self):
        assert _retain_registration_checkpoint(
            False,
            "at-present",
            {"status_code": 0, "error": "SSL_connect failed"},
        )
        assert not _retain_registration_checkpoint(
            False,
            "at-present",
            {"status_code": 401, "error": "token_invalid"},
        )
        assert not _retain_registration_checkpoint(
            True,
            "at-present",
            {"status_code": 200},
        )

    def test_edge_blocked_403_retains_the_checkpoint(self):
        """P1-B: a CF edge 403 is an egress verdict, not an account verdict.

        The token may be fine and only the exit was blocked; clearing the
        checkpoint re-submits the whole signup and hits ``user_already_exists``.
        """
        assert _retain_registration_checkpoint(
            False,
            "at-present",
            {"status_code": 403, "status": "unknown"},
        )
        # No ``status`` at all is still an edge verdict, not a token verdict.
        assert _retain_registration_checkpoint(
            False,
            "at-present",
            {"status_code": 403},
        )

    def test_a_token_verdict_still_drops_the_checkpoint(self):
        assert not _retain_registration_checkpoint(
            False,
            "at-present",
            {"status_code": 403, "status": "token_invalid"},
        )

    def test_the_edge_blocked_suffix_names_the_cause_without_reclassifying(self):
        _success, error, _create_error = _registration_outcome(
            True, {}, "at-present", {"status_code": 403, "status": "unknown"}
        )
        assert error == "access_token_probe_http_403:edge_blocked"
        # The leading token is unchanged, so the failure class is unchanged.
        assert classify_error(error) == classify_error("access_token_probe_http_403")

        _success, plain, _create_error = _registration_outcome(
            True, {}, "at-present", {"status_code": 403, "status": "token_invalid"}
        )
        assert plain == "access_token_probe_http_403"

    def test_checkpoint_round_trip_and_clear(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "accounts.sqlite3"
            with connection.database_path_override(db_path):
                assert storage.save_registration_checkpoint(
                    "User@Example.com",
                    "at_probe_pending",
                    {"access_token": "at", "device_id": "did"},
                )
                checkpoint = storage.get_registration_checkpoint("user@example.com")
                assert checkpoint["state"] == "at_probe_pending"
                assert checkpoint["payload"]["device_id"] == "did"
                assert storage.clear_registration_checkpoint("user@example.com")
                assert storage.get_registration_checkpoint("user@example.com") == {}


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
