import unittest
from unittest.mock import patch

from sms_tool.transport import http_client


class HttpClientRetryTests(unittest.TestCase):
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

        self.assertEqual(result, "ok")
        self.assertNotIn("Connection", calls[0]["headers"])
        self.assertEqual(calls[1]["headers"]["Connection"], "close")
        self.assertEqual(calls[1]["headers"]["Accept"], "application/json")

    def test_403_opens_session_circuit_for_following_requests(self):
        class Response:
            status_code = 403
            headers = {"Retry-After": "12"}

        class FakeSession:
            def get(self, _url, **_kwargs):
                return Response()

        session = FakeSession()
        first = http_client.request_with_retry(session, "get", "https://example.test", attempts=1)
        self.assertEqual(first.status_code, 403)
        with self.assertRaises(http_client.SessionCircuitOpen):
            http_client.request_with_retry(session, "get", "https://example.test", attempts=1)
        http_client.clear_session_circuit(session)
        self.assertEqual(
            http_client.request_with_retry(session, "get", "https://example.test", attempts=1).status_code, 403
        )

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

            self.assertEqual(out, "recovered")
            self.assertEqual(len(seen_curls), 2)
            self.assertIs(seen_curls[0], initial_curl)
            self.assertIsNot(seen_curls[1], initial_curl)
            self.assertEqual(sleeps, [http_client.SOCKET_RESET_FAST_RETRY_DELAY])
            self.assertLess(sleeps[0], 1.0)
            self.assertEqual(session.cookies.get("oai-did", domain="auth.openai.com"), "device-keep")
            self.assertEqual(session.proxies["https"], "socks5://127.0.0.1:1080")
            self.assertEqual(session.curl_options[CurlOpt.FORBID_REUSE], 0)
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

        self.assertEqual(out, "ok")
        self.assertEqual(sleeps, [2.0])


if __name__ == "__main__":
    unittest.main()
