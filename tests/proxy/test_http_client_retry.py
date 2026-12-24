import pytest
from unittest.mock import patch

from sms_tool.transport import http_client


class TestHttpClientRetryTests:
    def test_transient_retry_forces_fresh_connection(self):
        calls = []

        class FakeSession:
            def get(self, url, **kwargs):
                calls.append(kwargs)
                if len(calls) == 1:
                    raise RuntimeError("connection reset")
                return "ok"

        with patch.object(http_client.time, "sleep", return_value=None):
            result = http_client.request_with_retry(
                FakeSession(),
                "get",
                "https://example.test",
                attempts=2,
                retry_delay=0,
                headers={"Accept": "application/json"},
            )

        assert result == "ok"
        assert "Connection" not in calls[0]["headers"]
        assert calls[1]["headers"]["Connection"] == "close"
        assert calls[1]["headers"]["Accept"] == "application/json"

    def test_403_opens_session_circuit_for_following_requests(self):
        class Response:
            status_code = 403
            headers = {"Retry-After": "12"}

        class FakeSession:
            def get(self, _url, **_kwargs):
                return Response()

        session = FakeSession()
        first = http_client.request_with_retry(session, "get", "https://example.test", attempts=1)
        assert first.status_code == 403
        with pytest.raises(http_client.SessionCircuitOpen):
            http_client.request_with_retry(session, "get", "https://example.test", attempts=1)
        http_client.clear_session_circuit(session)
        assert http_client.request_with_retry(session, "get", "https://example.test", attempts=1).status_code == 403

    def test_curl35_socket_reset_rebuilds_curl_handle_and_uses_subsecond_fast_retry(self):
        from curl_cffi import requests as curl_requests
        from curl_cffi.const import CurlOpt

        session = curl_requests.Session(impersonate="firefox155")
        try:
            session.cookies.set("oai-did", "device-keep", domain="auth.openai.com")
            session.proxies = {"https": "socks5://127.0.0.1:1080"}
            session.curl_options[CurlOpt.FORBID_REUSE] = 0
            initial_curl = session.curl

            sleeps = []
            seen_curls = []

            def fake_request(method, url, **kwargs):
                seen_curls.append(session.curl)
                if len(seen_curls) == 1:
                    raise RuntimeError("Failed to perform, curl: (35) BoringSSL SSL_connect: Connection was reset")
                return "recovered"

            with (
                patch.object(session, "request", side_effect=fake_request),
                patch.object(http_client.time, "sleep", side_effect=sleeps.append),
            ):
                out = http_client.request_with_retry(
                    session,
                    "get",
                    "https://auth.openai.com/authorize",
                    attempts=3,
                    retry_delay=2.0,
                )

            assert out == "recovered"
            assert len(seen_curls) == 2
            assert seen_curls[0] is initial_curl
            assert seen_curls[1] is not initial_curl
            assert sleeps == [http_client.SOCKET_RESET_FAST_RETRY_DELAY]
            assert sleeps[0] < 1.0
            assert session.cookies.get("oai-did", domain="auth.openai.com") == "device-keep"
            assert session.proxies["https"] == "socks5://127.0.0.1:1080"
            assert session.curl_options[CurlOpt.FORBID_REUSE] == 0
        finally:
            session.close()

    def test_non_reset_timeout_keeps_standard_backoff(self):
        sleeps = []
        attempts = 0

        class TimeoutSession:
            def get(self, _url, **_kwargs):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    raise RuntimeError("Failed to perform, curl: (28) Operation timed out")
                return "ok"

        with patch.object(http_client.time, "sleep", side_effect=sleeps.append):
            out = http_client.request_with_retry(
                TimeoutSession(),
                "get",
                "https://auth.openai.com/authorize",
                attempts=2,
                retry_delay=2.0,
            )

        assert out == "ok"
        assert sleeps == [2.0]


if __name__ == "__main__":
    raise SystemExit(__import__("pytest").main([__file__, "-q"]))
